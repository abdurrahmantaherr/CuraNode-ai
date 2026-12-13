# Doctor Assistant v2: consultation workspace Design

Status: approved by the owner 2026-11-30. Builds on the v1 assistant (`backend/app/assistant/`, decision 16 in CLAUDE.md).

## 1. Problem

A doctor types a passport number into `/doctor/passport-lookup`, lands on a static record page and has
to find the Assistant. The Assistant is a reader: it cannot reason across the record, it withholds a
whole answer when one claim fails the check, and it answers nothing when the AI provider is down.

## 2. Goal

The doctor looks the patient up with the passport number, exactly as the project already does
(typed, pasted, or entered by a hardware scanner), lands in a consultation
workspace that already shows what the patient shared and an automatic briefing, and can ask any
question about the record and get a correct answer, without dead ends.

## 3. Decisions (owner, 2026-11-30)

1. **Consent stays.** The QR holds only the passport number. The workspace reads exactly the sections the patient shared, through the consent gateway. Unshared is "not shared", never guessed. No schema change.
2. **Record-grounded agent plus briefing.** No diagnosis and no dosing. The assistant answers with the recorded facts instead.
3. **No new scanner.** The existing passport lookup is the way in (owner, 2026-11-30: use the method the project already uses to share history). A camera scanner was built and removed on request.
4. **Superpowers workflow** (spec, plan, test first, verify before done).

## 4. Behaviour

### 4.1 Lookup to workspace
- The existing passport lookup form is unchanged. The consent check and the identical "not found" for every refusal are unchanged.
- A successful lookup redirects to `/{locale}/doctor/patient/{id}/assistant`. The record page stays one click away.

### 4.2 Consultation briefing (computed in code)
- **Snapshot**: age, gender, conditions, current medicines, allergies.
- **Needs attention**: the code-made highlights (out-of-range and rising labs, severe allergies, allergy and interaction findings).
- **Since last visit**: records dated after the newest visit (labs, prescriptions).
- **Care gaps**: a small rules table. A condition the record states implies a check at an interval (diabetes: HbA1c every 90 days, lipid yearly; hypertension: kidney function yearly). Each gap carries the last-done date and a day count computed in code. An unshared section is "not shared", never a gap.
- **Questions to ask**: templated prompts for the doctor to put to the patient, derived from findings and gaps. Never a diagnosis or a dose.
- A model writes the short narrative from these facts and passes the same check; with no usable model the facts-only text is used.

### 4.3 Agent
Plan-then-act, up to 8 tool rounds. New read-only tools: `get_prescriptions`, `get_timeline`, `get_lab_series`, `get_care_gaps`, `get_findings`, `date_math`. `date_math` is the only way to compute elapsed time, and its results are registered as computed values, so "how long since the last HbA1c?" is correct and verifiable. After each answer the server returns three follow-up suggestions built from the tools used. A streaming endpoint reports each tool as it runs.

### 4.4 No dead ends, still correct
- **Claim-level check.** The answer is split into sentences and bullets, each checked against this turn's tool results. Verified ones are kept, a failing one is replaced by "not confirmed in the records" naming the unsupported value. Two regenerations with the specific problems come before any fixed warning.
- **Deterministic answerer.** For the common intents the answer is composed in code from tool results. Used when no provider answers or when nothing in the model's answer can be confirmed. The response says `answered_by: "rules"`.
- **Kept on purpose**: consent, no diagnosis or dosing, the fixed "not a complete check" wording, "not shared" versus "nothing on file", an identical 404 for every refusal, access-log rows on every read, audit rows with no clinical text.

## 5. Interfaces (additive)
- `POST .../assistant/summary` keeps working and gains `snapshot`, `since_last_visit`, `care_gaps`, `questions`, `patient` (banner).
- `POST .../assistant/chat` gains `answered_by` (`ai` or `rules`), `followups`, `unconfirmed` (count of marked claims).
- `POST .../assistant/chat/stream` returns NDJSON: `{"event":"tool","name":...}` then `{"event":"answer", ...ChatOut}`.

## 6. Out of scope
Diagnosis and dosing suggestions; scan-to-share consent; any schema change; real patient data to a hosted model (needs the owner's written approval).

## 7. Risks
The check is a net, not a proof. The interaction table is a demo.
