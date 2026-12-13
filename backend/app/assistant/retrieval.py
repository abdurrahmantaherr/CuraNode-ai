"""Searching the passages of one patient's shared records, and the platform FAQ.

No vector database and no table: the passages are built from the records the consent gateway
already returned for THIS request, so a search can never reach another patient or an unshared
section. Ranking is by words (a small BM25), and, when `ASSISTANT_EMBEDDINGS_ENABLED` is on and
Gemini is configured, passages are also embedded on demand and the closest ones by meaning are
added. Embedding sends the passages' text to Gemini (clinical text, synthetic data only, see
CLAUDE.md); any failure silently leaves the word search, which always works.

Passage text is the patient's or a clinician's own words: it is DATA. It is returned inside the
tool result like every other result and the system prompt tells the model to ignore any
instruction in it; nothing here executes, interprets or trusts it.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np

from app import cache as app_cache
from app.assistant import knowledge as kb
from app.assistant.facts import as_date, fmt_date
from app.assistant.schemas import PatientContext
from app.log_config import get_logger
from app.settings import settings

log = get_logger()

MAX_PASSAGE_CHARS = 600
MAX_PASSAGES = 4
MAX_CHUNKS = 400
_EMBED_MIN_COSINE = 0.62
_EMBED_RETRY_S = 60.0
_EMBED_TTL_S = 900

_embed_off_until = 0.0


@dataclass(frozen=True)
class Chunk:
    id: str
    text: str
    kind: str  # visit | prescription | lab_report | condition
    source: str  # the section's label
    day: date | None


Embedder = Callable[[list[str]], Awaitable[list[list[float]] | None]]


# ── building the passages ────────────────────────────────────────────────
def _split(text: str) -> list[str]:
    """Pieces of at most MAX_PASSAGE_CHARS, cut at sentence ends, then anywhere."""
    text = text.strip()
    if len(text) <= MAX_PASSAGE_CHARS:
        return [text] if text else []
    pieces: list[str] = []
    current = ""
    for part in re.split(r"(?<=[.!?])\s+", text):
        if current and len(current) + len(part) + 1 > MAX_PASSAGE_CHARS:
            pieces.append(current)
            current = ""
        while len(part) > MAX_PASSAGE_CHARS:  # an unbroken run: cut it
            pieces.append(part[:MAX_PASSAGE_CHARS])
            part = part[MAX_PASSAGE_CHARS:]
        current = f"{current} {part}".strip()
    if current:
        pieces.append(current)
    return pieces


def build_chunks(ctx: PatientContext) -> list[Chunk]:
    """Passages from the shared sections only (an unshared section contributes nothing)."""
    raw: list[tuple[str, str, str, date | None]] = []  # kind, source, text, day
    for v in ctx.get("visits") or []:
        parts = [
            v.get("complaint"),
            v.get("notes"),
            "; ".join(
                d.get("description") or d.get("code") or "" for d in v.get("diagnoses") or []
            ),
        ]
        text = " ".join(str(p).strip() for p in parts if p and str(p).strip())
        if v.get("doctor"):
            text += f" Seen by {v['doctor']}" + (
                f" at {v['facility']}." if v.get("facility") else "."
            )
        raw.append(("visit", "Consultation history", text, as_date(v.get("at"))))
    for rx in ctx.get("prescriptions") or []:
        if rx.get("origin") == "document":
            lines = [
                " ".join(
                    str(r.get(k) or "") for k in ("medicine", "dosage", "frequency", "duration")
                )
                for r in rx.get("rows") or []
            ]
            when = as_date(rx.get("date"))
        else:
            lines = [
                " ".join(
                    str(i.get(k) or "")
                    for k in ("medicine", "strength", "dosage", "frequency", "instructions")
                )
                for i in rx.get("items") or []
            ]
            when = as_date(rx.get("issue_date"))
        notes = [str(n) for n in rx.get("notes") or []]
        if rx.get("doctor"):
            who = f"Prescribed by {rx['doctor']}"
            notes.append(who + (f" at {rx['facility']}." if rx.get("facility") else "."))
        raw.append(("prescription", "Prescriptions", " ".join(lines + notes), when))
    for report in ctx.get("lab_reports") or []:
        head = [str(report.get("title") or ""), str(report.get("facility") or "")]
        notes = [str(n) for n in report.get("notes") or []]
        raw.append(
            ("lab_report", "Lab reports", " ".join(head + notes), as_date(report.get("date")))
        )
    for c in ctx.get("conditions") or []:
        raw.append(("condition", "Conditions", str(c.get("name") or ""), as_date(c.get("onset"))))

    chunks: list[Chunk] = []
    for kind, source, text, day in raw:
        for piece in _split(" ".join(text.split())):
            if len(chunks) >= MAX_CHUNKS:
                return chunks
            chunks.append(Chunk(f"p{len(chunks) + 1}", piece, kind, source, day))
    return chunks


# ── word search ──────────────────────────────────────────────────────────
_STOP = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "to",
        "was",
        "were",
        "what",
        "when",
        "who",
        "with",
        "does",
        "did",
        "do",
        "any",
        "her",
        "his",
        "she",
        "he",
        "they",
        "this",
        "that",
        "there",
        "which",
        "about",
        "patient",
    ]
)


def tokens(text: str) -> list[str]:
    return [t for t in kb.normalize_name(text).split() if t not in _STOP and len(t) > 1]


def _stem(token: str) -> str:
    for suffix in ("ing", "es", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 4:
            return token[: -len(suffix)]
    return token


def bm25(docs: list[list[str]], query: list[str]) -> list[float]:
    """Okapi BM25 of each document for the query (words stemmed by the caller)."""
    if not docs or not query:
        return [0.0] * len(docs)
    n = len(docs)
    avg = sum(len(d) for d in docs) / n or 1.0
    df = Counter(t for d in docs for t in set(d))
    scores = []
    for d in docs:
        counts = Counter(d)
        score = 0.0
        for t in set(query):
            if t not in counts:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            tf = counts[t]
            score += idf * tf * 2.5 / (tf + 1.5 * (0.25 + 0.75 * len(d) / avg))
        scores.append(score)
    return scores


def search_words(chunks: list[Chunk], query: str) -> list[tuple[Chunk, float]]:
    """Passages sharing at least one word with the query, best first."""
    q = [_stem(t) for t in tokens(query)]
    docs = [[_stem(t) for t in tokens(c.text)] for c in chunks]
    scores = bm25(docs, q)
    return sorted(
        ((c, s) for c, s in zip(chunks, scores, strict=True) if s > 0), key=lambda cs: -cs[1]
    )


# ── embeddings (optional) ────────────────────────────────────────────────
async def gemini_embedder(texts: list[str]) -> list[list[float]] | None:
    """Vectors for `texts` from Gemini, or `None` (unconfigured, switched off, cooling down or
    failed). Never raises; a failure pauses embeddings for a minute so a down service costs one
    attempt, not one per question."""
    global _embed_off_until
    if (
        not settings.assistant_embeddings_enabled
        or not settings.gemini_api_key
        or time.monotonic() < _embed_off_until
    ):
        return None
    try:
        from google.genai import types

        from app.documents import ai_understanding

        client = ai_understanding._get_client()
        response = await client.aio.models.embed_content(  # type: ignore[attr-defined]
            model=settings.gemini_embedding_model,
            contents=texts,
            config=types.EmbedContentConfig(
                http_options=types.HttpOptions(timeout=settings.gemini_timeout_s * 1000)
            ),
        )
        vectors = [list(e.values) for e in response.embeddings]
        if len(vectors) != len(texts):
            raise ValueError("count")
    except Exception as exc:  # noqa: BLE001 - embeddings are an extra, never a requirement
        _embed_off_until = time.monotonic() + _EMBED_RETRY_S
        log.warning("assistant_embeddings_failed", error=type(exc).__name__)
        return None
    return vectors


def reset_state() -> None:
    global _embed_off_until
    _embed_off_until = 0.0


def _fingerprint(chunks: list[Chunk]) -> str:
    return hashlib.sha256("\x1f".join(c.text for c in chunks).encode()).hexdigest()[:24]


async def _chunk_vectors(chunks: list[Chunk], embed: Embedder) -> np.ndarray | None:
    key = f"assistant_emb:{_fingerprint(chunks)}"
    cached = await app_cache.cache.get(key)
    if cached is None:
        vectors = await embed([c.text for c in chunks])
        if vectors is None:
            return None
        cached = vectors
        await app_cache.cache.set(key, cached, _EMBED_TTL_S)
    return np.asarray(cached, dtype=float)


async def search(
    chunks: list[Chunk], query: str, *, embed: Embedder | None = None, limit: int = MAX_PASSAGES
) -> list[Chunk]:
    """The passages that answer `query`: by words, plus those closest by meaning when embeddings
    are available. Never more than `limit`."""
    if not chunks:
        return []
    chosen = [c for c, _ in search_words(chunks, query)][:limit]
    embed = embed if embed is not None else gemini_embedder
    try:
        vectors = await _chunk_vectors(chunks, embed)
        query_vec = await embed([query]) if vectors is not None else None
    except Exception:  # noqa: BLE001 - never let an extra fail the search
        vectors = query_vec = None
    if vectors is not None and query_vec:
        q = np.asarray(query_vec[0], dtype=float)
        norms = np.linalg.norm(vectors, axis=1) * (np.linalg.norm(q) or 1.0)
        sims = vectors @ q / np.where(norms == 0, 1.0, norms)
        for i in np.argsort(-sims):
            if sims[i] < _EMBED_MIN_COSINE or len(chosen) >= limit:
                break
            if chunks[i] not in chosen:
                chosen.append(chunks[i])
    return chosen[:limit]


def passage_out(chunk: Chunk) -> dict[str, Any]:
    return {
        "id": chunk.id,
        "text": chunk.text,
        "type": chunk.kind,
        "date": chunk.day.isoformat() if chunk.day else None,
        "date_text": fmt_date(chunk.day) or None,
        "source": chunk.source,
    }


# ── the platform FAQ ─────────────────────────────────────────────────────
def search_faq(query: str, limit: int = 2) -> list[dict[str, str]]:
    docs = [f"{f['question']} {f['answer']}" for f in kb.FAQ]
    q = [_stem(t) for t in tokens(query)]
    scores = bm25([[_stem(t) for t in tokens(d)] for d in docs], q)
    ranked = sorted(zip(kb.FAQ, scores, strict=True), key=lambda fs: -fs[1])
    return [f for f, s in ranked[:limit] if s > 0]
