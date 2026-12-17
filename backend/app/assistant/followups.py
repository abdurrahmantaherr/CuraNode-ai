"""Follow-up suggestions shown under an answer (pure, built in code, not by the model).

Each suggestion is a catalogue key for a short question the doctor can send with one click. They are
chosen from what the patient SHARED (never offer to look at an unshared section) and skip a topic the
answer just covered, so the chips move the consultation forward instead of repeating it.
"""

from __future__ import annotations

from collections.abc import Iterable

MAX_FOLLOWUPS = 3

# (catalogue key, the tool whose topic it opens, sections of which at least one must be shared)
_CANDIDATES: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("assistant.followup.needs_attention", "get_findings", frozenset()),  # always possible
    ("assistant.followup.lab_trend", "get_lab_series", frozenset({"lab_reports"})),
    ("assistant.followup.care_gaps", "get_care_gaps", frozenset({"lab_reports"})),
    (
        "assistant.followup.what_changed",
        "get_timeline",
        frozenset({"visits", "lab_reports", "prescriptions"}),
    ),
    (
        "assistant.followup.interactions",
        "check_interactions",
        frozenset({"medications", "prescriptions"}),
    ),
    ("assistant.followup.rx_history", "get_prescriptions", frozenset({"prescriptions"})),
    ("assistant.followup.last_visit", "get_visits", frozenset({"visits"})),
    ("assistant.followup.conditions", "get_conditions", frozenset({"conditions", "visits"})),
)
ALL_KEYS = tuple(key for key, _tool, _sections in _CANDIDATES)


def followups_for(used_tools: Iterable[str], shared: frozenset[str]) -> list[str]:
    """Up to three catalogue keys, in a fixed order, for topics not yet covered and shared."""
    used = set(used_tools)
    out = []
    for key, tool, needs in _CANDIDATES:
        if tool in used or (needs and not (needs & shared)):
            continue
        out.append(key)
    return out[:MAX_FOLLOWUPS]
