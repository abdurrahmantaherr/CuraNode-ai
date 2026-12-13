"""Doctor Assistant: an AI summary and a chat about ONE patient's shared record, for a verified doctor.

Findings (out-of-range and rising labs, severe allergies, allergy and interaction checks) are worked
out in code (`facts`); a model only phrases the summary and drives the chat through read-only tools
(`tools`, `llm`); every answer is checked against the tool results before it is shown (`verify`).
Nothing here may read another patient's clinical tables directly: the consent gateway is the only
door (`data`). Only synthetic patient data may be sent to a hosted model (CLAUDE.md).
"""
