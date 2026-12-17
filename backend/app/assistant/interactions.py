"""What FDA drug labels say about other drugs: a read-only snapshot, loaded once.

`datasets/fda_label_interactions.json` is built offline by
`backend/ops/scripts/build_label_interactions.py` from the "Drug Interactions" section of each
drug's FDA label (openFDA, CC0). This module only READS that file; the app never calls openFDA.

What a result here means, and does not mean:

* A MENTION: the label for drug A names drug B (or a class B belongs to) in its drug-interactions
  section, and the label's own sentence is kept as the evidence. It is a pointer to something worth
  reading, in the label's words.
* It is NOT a severity (a label gives none), NOT a clinical verdict, and the ABSENCE of a mention
  is NOT "no interaction": a drug whose label was not read, or an interaction a label describes in
  words this snapshot did not match, is simply not here. `known()` says which drugs have any data
  at all, so a medicine with none is reported as "not checked", never as clear.

A missing or damaged file makes the snapshot empty (and logs a warning): the assistant then falls
back to the curated table alone and says so, rather than failing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.assistant import knowledge as kb
from app.log_config import get_logger

log = get_logger()

DATA_FILE = Path(__file__).parent / "datasets" / "fda_label_interactions.json"


@dataclass(frozen=True)
class Mention:
    label_of: str  # the drug whose label says it
    other: str
    via_class: str  # "" when the label names the drug itself
    quote: str  # the label's sentence; "" when it sits in a table (not quoted)
    effective: str  # the label's date, YYYY-MM-DD


@dataclass(frozen=True)
class Snapshot:
    built: str = ""
    labels: dict[str, str] = field(default_factory=dict)  # drug -> date of the label that was read
    pairs: dict[frozenset[str], tuple[Mention, ...]] = field(default_factory=dict)

    @property
    def drugs(self) -> frozenset[str]:
        return frozenset(self.labels)

    @property
    def empty(self) -> bool:
        return not self.pairs


def parse(raw: object) -> Snapshot:
    """A snapshot from the decoded JSON. A row that is not the right shape is skipped, never trusted."""
    if not isinstance(raw, dict):
        raise TypeError("not an object")
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    labels = {
        str(drug): str(info.get("effective") or "")
        for drug, info in (raw.get("labels") or {}).items()
        if isinstance(info, dict)
    }
    grouped: dict[frozenset[str], list[Mention]] = {}
    for row in raw.get("mentions") or []:
        if not (isinstance(row, list) and len(row) == 4 and all(isinstance(x, str) for x in row)):
            continue
        label_of, other, via, quote = row
        if not label_of or not other or label_of == other:
            continue
        mention = Mention(label_of, other, via, quote, labels.get(label_of, ""))
        grouped.setdefault(frozenset({label_of, other}), []).append(mention)
    return Snapshot(
        built=str(meta.get("built") or ""),
        labels=labels,
        pairs={pair: tuple(items[:2]) for pair, items in grouped.items()},
    )


def load(path: Path | None = None) -> Snapshot:
    """The snapshot in `path` (default: the shipped file, looked up when called so tests can move it)."""
    return parse(json.loads((path or DATA_FILE).read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def snapshot() -> Snapshot:
    try:
        return load()
    except FileNotFoundError:
        log.warning("interaction_snapshot_missing")
    except (
        OSError,
        ValueError,
        TypeError,
    ) as exc:  # a damaged file: the class only, never its content
        log.warning("interaction_snapshot_unreadable", error=type(exc).__name__)
    return Snapshot()


def reset() -> None:
    """Forget the loaded snapshot (tests point `DATA_FILE` elsewhere and call this)."""
    snapshot.cache_clear()
    known.cache_clear()


def lookup(a: str, b: str) -> tuple[Mention, ...]:
    """The label mentions between two drugs (canonical names), at most one from each label."""
    return snapshot().pairs.get(frozenset({a, b}), ())


@lru_cache(maxsize=1)
def known() -> frozenset[str]:
    """Every drug this check has ANY data for: a curated pair, a label that was read, or a drug a
    label names. A medicine outside it was not checked at all."""
    snap = snapshot()
    names = set(snap.drugs)
    for pair in snap.pairs:
        names |= pair
    for pair in kb.INTERACTIONS:
        names |= pair
    return frozenset(names)


def is_known(drug: str) -> bool:
    return kb.canonical_drug(drug) in known()


def source_label() -> str:
    """The chip shown with an answer that used the snapshot, or '' when there is none."""
    snap = snapshot()
    if snap.empty:
        return ""
    when = f", snapshot {snap.built}" if snap.built else ""
    return f"FDA drug labels via openFDA{when} (label mentions, not a severity)"
