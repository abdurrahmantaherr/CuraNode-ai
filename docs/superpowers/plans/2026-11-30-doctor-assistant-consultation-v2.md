# Doctor Assistant v2 (consultation workspace) Implementation Plan

> **For agentic workers:** use superpowers:executing-plans (or subagent-driven-development). Test first, systematic debugging on a failure, verification-before-completion at the end. Steps use checkboxes.

**Goal:** look the patient up by passport number (the existing method), land in a workspace that already shows the shared history and a briefing, ask anything about the record and get a correct answer without dead ends.

**Architecture:** the v1 package `backend/app/assistant/` gains `brief.py` (pure) and `answers.py` (pure); tools, verifier, service and page are extended. No table, no migration.

**Spec:** `docs/superpowers/specs/2026-11-30-doctor-assistant-consultation-design.md`

## Global constraints
- Branch `feature/doctor-chatbot`. Never commit or push unless asked. Never touch the shared database from a script. Synthetic data only to a hosted model.
- Every read of a patient's record goes through `assistant/data.py` (the consent gateway). No tool takes a patient id. No clinical text in logs or audit rows.
- Nothing found from a table says "not a complete check" (fixed wording in `knowledge.py`).
- Every new string is a catalogue key in both `en.json` and `ur.json`. New CSS goes in `pages.css`. Bump the asset `?v=`.
- Ruff-clean (`uv run ruff check backend tests alembic`, `uv run ruff format backend tests`). Full suite expects only the known `24:00` failure.

## Tasks

### Task 1: Lookup to workspace (spec 4.1)
- [x] Test: a granted lookup redirects to `/{loc}/doctor/patient/{id}/assistant`; a refusal is still the identical 404 page; update the tests that pin the old redirect.
- [x] Change `doctor_lookup_submit`; keep the record link on the workspace.
- [x] No scanner (owner's decision): the lookup form is unchanged.

### Task 2: Briefing (spec 4.2)
- [x] Tests for `brief.py`: snapshot, since-last-visit dates, care-gap rules with computed day counts, "not shared" is never a gap, questions derived from findings, every number registered in `computed_values`.
- [x] Implement `brief.py` and the rules table in `knowledge.py`; extend `SummaryOut` and `service.summary`; the model prompt receives the briefing facts.

### Task 3: Tools (spec 4.3)
- [x] Tests per tool (found, not found, not shared, bad arguments): `get_prescriptions`, `get_timeline`, `get_lab_series`, `get_care_gaps`, `get_findings`, `date_math`; `date_math` results enter `computed_values` and a correct "days since" passes the verifier while a wrong one fails.
- [x] Implement; update the tool-set assertions and `_TOOL_SOURCES`.

### Task 4: Agent loop, follow-ups, streaming (spec 4.3)
- [x] Tests: raised round cap, follow-ups built from tools used, stream event order (`tool`... then `answer`), consent refusal on the stream is the identical 404.
- [x] Implement settings, prompt, `followups`, the stream route.

### Task 5: Claim-level check and deterministic answerer (spec 4.4)
- [x] Tests: keep/mark/drop per sentence, regenerate twice, fixed warning only when nothing survives; every intent answered in code; an outage returns `answered_by: "rules"` with the right facts; forbidden phrases and advice still refused.
- [x] Implement `verify.check_claims`, `answers.py`, wire into `service.chat`.

### Task 6: Workspace UI
- [x] Tests (web + node): banner, briefing cards, chips, step indicator, answered_by note, Urdu keys, no clinical text rendered by the server.
- [x] Implement template, `assistant.js`, CSS; check desktop, phone and Urdu in a browser.

### Task 7: Evaluation and docs
- [x] Extend the golden set with consultation questions (what changed, what to ask, how long since X, compare visits, care gaps) and bad-model cases.
- [ ] `ASSISTANT_LIVE=1` run on Groq and `gemini-3-flash-preview`; report real counts (see CLAUDE.md decision 16).
- [x] Update CLAUDE.md decision 16 and remove stale statements.
- [x] Full suite, ruff, node tests.
