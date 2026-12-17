"""The tool-calling loop of the Doctor Assistant: a model asks for tools, code runs them, the model
answers from what they returned.

What this module is: a provider-agnostic loop (`run_tool_loop`) over small stateful backends, one
per provider (Gemini function calling; Groq and OpenRouter through the OpenAI-compatible `tools`
API). It reuses the existing provider chain's rules: providers in `AI_PROVIDER_ORDER` that have a
key, skipping any in cooldown, failure kinds and cooldowns from `ai_providers.note_failure`, one
overall time ceiling (`ASSISTANT_TIMEOUT_S`).

What it is not: it never decides whether an answer is TRUSTED (that is `verify`, step 5), and the
model never reaches data except through `tools.call_tool`, which validates every argument and
refuses a `patient_id`. The loop is bounded: at most `ASSISTANT_MAX_TOOL_ROUNDS` rounds of tool
calls, then one final turn with tools switched off. A provider that fails part-way is abandoned and
the next one starts from scratch (a half-finished conversation is never moved between providers).

Privacy: what leaves the machine is the question, the last few turns the client sent, and the tool
results (a patient's clinical facts, no ids, no names). Only synthetic patient data may be used
(CLAUDE.md). Keys, prompts, tool results and answers are never logged: a failure logs the
provider and an error class.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.assistant.tools import Tool, acall_tool
from app.documents import ai_providers, ai_understanding
from app.log_config import get_logger
from app.settings import settings

log = get_logger()

MAX_CALLS_PER_STEP = 6  # a model asking for more tools than this in one turn is not behaving


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any]
    id: str = ""


@dataclass(frozen=True)
class Step:
    """One model turn: tool calls to run, or the final text."""

    text: str = ""
    calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class ToolRecord:
    name: str
    args: dict[str, Any]
    result: dict[str, Any]


@dataclass
class LoopResult:
    text: str
    records: list[ToolRecord] = field(default_factory=list)
    provider: str = ""
    rounds: int = 0


class Backend(Protocol):
    """One provider's side of a conversation. Never raises: a failure is reported to
    `ai_providers.note_failure` and `next` returns `None`."""

    name: str

    async def start(
        self, system: str, history: list[dict[str, str]], question: str, tools: list[Tool]
    ) -> None: ...

    async def next(self, *, allow_tools: bool) -> Step | None: ...

    def feed(self, results: list[tuple[ToolCall, dict[str, Any]]]) -> None: ...


_MAX_RETRY_WAIT_S = 6.0


def _short_retry_after(response: httpx.Response) -> float | None:
    """Seconds to wait before one retry, for a 429 that says it clears soon; else `None`."""
    if response.status_code != 429:
        return None
    try:
        wait = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return wait if 0 < wait <= _MAX_RETRY_WAIT_S else None


def _failed(name: str, exc: BaseException) -> None:
    """Record a provider failure; a timeout also keeps it out of the next questions for a while, so
    one slow provider costs one wait, not one per question."""
    ai_providers.note_failure(name, exc, reason="invalid_response")
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        ai_providers.start_cooldown(name, settings.assistant_timeout_cooldown_s)


def _as_data(result: dict[str, Any]) -> str:
    """A tool result as the model sees it: JSON, labelled as data."""
    return json.dumps({"record_data": result}, default=str, ensure_ascii=False)


# ── Gemini ───────────────────────────────────────────────────────────────
class GeminiBackend:
    name = "gemini"

    def __init__(self) -> None:
        self._contents: list[Any] = []
        self._config_args: dict[str, Any] = {}
        self._tools: list[Any] = []

    async def start(
        self, system: str, history: list[dict[str, str]], question: str, tools: list[Tool]
    ) -> None:
        from google.genai import types

        for turn in history:
            role = "user" if turn["role"] == "user" else "model"
            self._contents.append(
                types.Content(role=role, parts=[types.Part(text=turn["content"])])
            )
        self._contents.append(types.Content(role="user", parts=[types.Part(text=question)]))
        self._config_args = {"system_instruction": system, "temperature": 0}
        self._tools = [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name=t.name, description=t.description, parameters_json_schema=t.parameters
                    )
                    for t in tools
                ]
            )
        ]

    async def next(self, *, allow_tools: bool) -> Step | None:
        try:
            from google.genai import types

            mode = (
                types.FunctionCallingConfigMode.AUTO
                if allow_tools
                else types.FunctionCallingConfigMode.NONE
            )
            response = await asyncio.wait_for(
                ai_understanding._get_client().aio.models.generate_content(  # type: ignore[attr-defined]
                    model=settings.gemini_model,
                    contents=self._contents,
                    config=types.GenerateContentConfig(
                        **self._config_args,
                        tools=self._tools,
                        tool_config=types.ToolConfig(
                            function_calling_config=types.FunctionCallingConfig(mode=mode)
                        ),
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(
                            disable=True
                        ),
                        # Reading tool results and phrasing a few sentences needs no long reasoning;
                        # left at its default a Gemini 3 model took over 20 s for one turn.
                        thinking_config=types.ThinkingConfig(
                            thinking_level=types.ThinkingLevel.LOW
                        ),
                        http_options=types.HttpOptions(
                            timeout=settings.assistant_step_timeout_s * 1000
                        ),
                    ),
                ),
                timeout=settings.assistant_step_timeout_s,
            )
            content = response.candidates[0].content
            calls = tuple(
                ToolCall(fc.name, dict(fc.args or {}), fc.id or "")
                for fc in (response.function_calls or [])
            )
            text = "" if calls else (response.text or "")
        except Exception as exc:  # noqa: BLE001 - any failure means "next provider"
            _failed("gemini", exc)
            return None
        # Keep the model's own turn exactly as returned (Gemini needs its thought signatures back).
        self._contents.append(content)
        return Step(text=text, calls=calls)

    def feed(self, results: list[tuple[ToolCall, dict[str, Any]]]) -> None:
        from google.genai import types

        self._contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part.from_function_response(
                        name=call.name, response={"record_data": result}
                    )
                    for call, result in results
                ],
            )
        )


# ── Groq and OpenRouter (OpenAI-compatible tool calling) ─────────────────
class OpenAIBackend:
    def __init__(
        self, name: str, url: str, api_key: str, model_id: str, headers: dict | None = None
    ):
        self.name = name
        self._url, self._model = url, model_id
        self._headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        self._headers.update(headers or {})
        self._messages: list[dict[str, Any]] = []
        self._tools: list[dict[str, Any]] = []

    async def start(
        self, system: str, history: list[dict[str, str]], question: str, tools: list[Tool]
    ) -> None:
        self._messages = [{"role": "system", "content": system}]
        self._messages += [{"role": t["role"], "content": t["content"]} for t in history]
        self._messages.append({"role": "user", "content": question})
        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    async def next(self, *, allow_tools: bool) -> Step | None:
        body = {
            "model": self._model,
            "temperature": 0,
            "messages": self._messages,
            "tools": self._tools,
            "tool_choice": "auto" if allow_tools else "none",
        }
        if "gpt-oss" in self._model:
            # Reading a few tool results does not need long reasoning; at the default a turn took
            # 6-15 s and used most of a free tier's token budget.
            body["reasoning_effort"] = "low"
        try:
            async with ai_providers._http_client(settings.assistant_step_timeout_s) as client:
                response = await asyncio.wait_for(
                    client.post(self._url, headers=self._headers, json=body),
                    timeout=settings.assistant_step_timeout_s,
                )
                wait = _short_retry_after(response)
                if wait is not None:
                    # A rate limit that clears in a few seconds is worth waiting out once.
                    await asyncio.sleep(wait)
                    response = await asyncio.wait_for(
                        client.post(self._url, headers=self._headers, json=body),
                        timeout=settings.assistant_step_timeout_s,
                    )
                response.raise_for_status()
                message = response.json()["choices"][0]["message"]
            calls = tuple(
                ToolCall(
                    tc["function"]["name"],
                    json.loads(tc["function"].get("arguments") or "{}"),
                    tc.get("id", ""),
                )
                for tc in message.get("tool_calls") or []
            )
            text = "" if calls else (message.get("content") or "")
        except Exception as exc:  # noqa: BLE001 - any failure means "next provider"
            _failed(self.name, exc)
            return None
        self._messages.append(message)
        return Step(text=text, calls=calls)

    def feed(self, results: list[tuple[ToolCall, dict[str, Any]]]) -> None:
        for call, result in results:
            self._messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": _as_data(result)}
            )


def provider_names() -> list[str]:
    """Configured providers in `ASSISTANT_PROVIDER_ORDER` (else the shared order)."""
    wanted = [n.strip().lower() for n in settings.assistant_provider_order.split(",") if n.strip()]
    if not wanted:
        return ai_providers.configured_providers()
    return [
        n
        for n in dict.fromkeys(wanted)
        if n in ai_providers.ALL_PROVIDERS and ai_providers.has_key(n)
    ]


def default_backends() -> list[Backend]:
    """One backend per configured provider, in `AI_PROVIDER_ORDER`."""
    out: list[Backend] = []
    for name in provider_names():
        if name == "gemini":
            out.append(GeminiBackend())
        elif name == "groq":
            out.append(
                OpenAIBackend(
                    "groq",
                    ai_providers._GROQ_URL,
                    settings.groq_api_key,
                    settings.groq_model,
                )
            )
        elif name == "openrouter":
            out.append(
                OpenAIBackend(
                    "openrouter",
                    ai_providers._OPENROUTER_URL,
                    settings.openrouter_api_key,
                    settings.openrouter_model,
                    {"X-Title": "CuraNode-AI"},
                )
            )
    return out


# ── the loop ─────────────────────────────────────────────────────────────
async def _converse(
    backend: Backend,
    system: str,
    history: list[dict[str, str]],
    question: str,
    tools: dict[str, Tool],
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> LoopResult | None:
    await backend.start(system, history, question, list(tools.values()))
    records: list[ToolRecord] = []
    rounds = settings.assistant_max_tool_rounds
    for round_no in range(rounds + 1):
        allow = round_no < rounds  # the last turn has tools switched off: answer now
        step = await backend.next(allow_tools=allow)
        if step is None:
            return None
        if not step.calls:
            text = step.text.strip()
            if not text:
                ai_providers.note_failure(backend.name, reason="empty_answer")
                return None
            return LoopResult(text=text, records=records, provider=backend.name, rounds=round_no)
        if not allow or len(step.calls) > MAX_CALLS_PER_STEP:
            ai_providers.note_failure(backend.name, reason="tool_misuse")
            return None
        results = []
        for call in step.calls:
            if on_event is not None:
                on_event({"event": "tool", "name": call.name})
            result = await acall_tool(tools, call.name, call.args)
            records.append(ToolRecord(call.name, call.args, result))
            results.append((call, result))
        backend.feed(results)
    return None  # unreachable: the last round never accepts calls


async def run_tool_loop(
    *,
    system: str,
    history: list[dict[str, str]],
    question: str,
    tools: dict[str, Tool],
    backends: Callable[[], list[Backend]] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> LoopResult | None:
    """The first provider that completes a conversation, or `None` when none does (no key, all
    cooling down, errors, or the time ceiling). Each provider starts from a clean slate."""
    deadline = time.monotonic() + settings.assistant_timeout_s
    for backend in (backends or default_backends)():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.warning("assistant_deadline_reached")
            break
        if ai_providers.in_cooldown(backend.name):
            log.info("ai_provider_skipped", provider=backend.name, why="cooldown")
            continue
        try:
            result = await asyncio.wait_for(
                _converse(backend, system, history, question, tools, on_event), timeout=remaining
            )
        except Exception as exc:  # noqa: BLE001 - a provider bug must never break the page
            ai_providers.note_failure(backend.name, exc)
            continue
        if result is not None:
            log.info("ai_provider_used", provider=backend.name)
            return result
    return None
