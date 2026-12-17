"""Build the FDA drug-label interaction snapshot (a one-off step a developer runs).

For each drug in `label_mining.DRUGS` it asks the public openFDA service for the newest
single-ingredient prescription label, keeps that label's "Drug Interactions" section, finds the
other drugs (and drug classes) the section names, and writes the result to
`backend/app/assistant/datasets/fda_label_interactions.json`. The app reads only that file; it never
calls openFDA.

    uv run python backend/ops/scripts/build_label_interactions.py
    uv run python backend/ops/scripts/build_label_interactions.py --cache .label_cache
    uv run python backend/ops/scripts/build_label_interactions.py --offline --cache .label_cache
    uv run python backend/ops/scripts/build_label_interactions.py --review-sample sample.csv --review all.csv
    uv run python backend/ops/scripts/build_label_interactions.py --only digoxin,warfarin --dry-run

What leaves this machine: a drug NAME, in the URL, to https://api.fda.gov. There is no patient data
anywhere in this script. openFDA's data is CC0 (https://open.fda.gov/license/); its API has its own
rate limits (this script stays well under them) and its terms say not to rely on it for medical
decisions, which is why the assistant shows these as label mentions to review, never as a verdict.

`--cache DIR` keeps each drug's chosen label text, so a rebuild with new matching rules needs no
network (`--offline`). For a pharmacist: `--review-sample FILE.csv` writes the short priority list
(every curated pair, with the ones no label supports flagged, plus a seeded random sample of mentions:
100 where a drug is named and 10 from each of the 12 biggest drug classes, the noisiest kind) and
`--review FILE.csv` writes everything. Both have empty `reviewer_decision` and `reviewer_comment`
columns to fill in. (Add `--dry-run` to write only these files and leave the shipped snapshot alone.)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

# Runnable directly, like the other scripts here.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.assistant import knowledge as kb
from app.assistant import label_mining as lm

API = "https://api.fda.gov/drug/label.json"
OUT = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "assistant"
    / "datasets"
    / "fda_label_interactions.json"
)
PAUSE_S = 0.5  # 120 requests a minute: half of the 240 an anonymous client is allowed
USER_AGENT = "curanode-ai-label-snapshot/1.0 (drug names only; no patient data)"


def _get(params: dict[str, str | int], what: str) -> dict:
    """One openFDA request, retried on a busy or failing service. `{}` when nothing matched."""
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    request = urllib.request.Request(f"{API}?{query}", headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                time.sleep(PAUSE_S)
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:  # openFDA's way of saying "no match"
                time.sleep(PAUSE_S)
                return {}
            if exc.code == 429 or exc.code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            time.sleep(5 * (attempt + 1))
    raise SystemExit(f"openFDA did not answer for {what}; try again later")


def _exact_names(name: str, drug: str, *, prescription: bool) -> list[str]:
    """The exact generic names (most labels first) under which `name` is single-ingredient."""
    search = f'openfda.generic_name:"{name}" AND _exists_:drug_interactions'
    if prescription:
        search += ' AND openfda.product_type:"HUMAN PRESCRIPTION DRUG"'
    data = _get(
        {"search": search, "count": "openfda.generic_name.exact", "limit": 100}, f"{drug} (names)"
    )
    target = lm.generic_key(lm.US_NAMES.get(drug, drug))
    terms = [t for t in data.get("results", []) if lm.generic_key(t["term"]) == target]
    return [t["term"] for t in sorted(terms, key=lambda t: -t["count"])]


def fetch_label(drug: str) -> lm.LabelText | None:
    """The newest single-ingredient label with a drug-interactions section: a prescription one if
    there is one, else any. Two small requests instead of downloading many large labels."""
    name = lm.US_NAMES.get(drug, drug)
    for prescription in (True, False):
        for term in _exact_names(name, drug, prescription=prescription):
            search = f'openfda.generic_name.exact:"{term}" AND _exists_:drug_interactions'
            if prescription:
                search += ' AND openfda.product_type:"HUMAN PRESCRIPTION DRUG"'
            data = _get(
                {"search": search, "limit": 3, "sort": "effective_time:desc"}, f"{drug} (label)"
            )
            if label := lm.pick_label(data.get("results", []), drug):
                return label
    return None


def label_for(drug: str, cache: Path | None, offline: bool) -> lm.LabelText | None:
    path = cache / f"{drug.replace(' ', '_')}.json" if cache else None
    if path and path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return lm.LabelText(**data) if data else None
    if offline:
        return None
    label = fetch_label(drug)
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(label.__dict__ if label else None, ensure_ascii=False), encoding="utf-8"
        )
    return label


def write_snapshot(path: Path, snapshot: dict) -> None:
    """One mention per line, so a rebuild shows up as a readable diff."""
    mentions = snapshot["mentions"]
    lines = [
        "{",
        f'"meta": {json.dumps(snapshot["meta"], ensure_ascii=False)},',
        f'"labels": {json.dumps(snapshot["labels"], ensure_ascii=False)},',
        '"mentions": [',
        *(
            json.dumps(m, ensure_ascii=False) + ("," if i < len(mentions) - 1 else "")
            for i, m in enumerate(mentions)
        ),
        "]",
        "}",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def unsupported_curated(snapshot: dict) -> list[tuple[str, str]]:
    """The curated pairs that no label mentions: the first thing a reviewer should look at."""
    supported = {frozenset((m[0], m[1])) for m in snapshot["mentions"]}
    return sorted(tuple(sorted(p)) for p in kb.INTERACTIONS if frozenset(p) not in supported)


def write_review(path: Path, snapshot: dict, *, sample: bool) -> int:
    """A CSV for a pharmacist, with empty `reviewer_decision` / `reviewer_comment` columns to fill
    in. `sample=True` is the short priority list (see `label_mining.review_rows`); otherwise it is
    everything. Opens in Excel (UTF-8 with a byte-order mark). Returns the number of rows."""
    rows = lm.review_rows(snapshot, kb.INTERACTIONS, sample=sample)
    counters: dict[str, int] = {}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(lm.REVIEW_COLUMNS)
        for row in rows:
            counters[row.section] = counters.get(row.section, 0) + 1
            writer.writerow(row.cells(counters[row.section]))
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cache", type=Path, help="keep each chosen label text here")
    parser.add_argument("--offline", action="store_true", help="use only the cache")
    parser.add_argument("--only", help="comma-separated drug names (testing)")
    parser.add_argument("--review", type=Path, help="also write EVERY pair and mention as a CSV")
    parser.add_argument(
        "--review-sample",
        type=Path,
        help="also write the short priority CSV for a pharmacist (curated pairs + a seeded sample)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the figures, write nothing")
    parser.add_argument("--workers", type=int, default=4, help="drugs fetched at once")
    args = parser.parse_args()

    wanted = [d.strip() for d in args.only.split(",")] if args.only else list(lm.DRUGS)
    labels: dict[str, lm.LabelText] = {}
    missing: list[str] = []
    todo = [d for d in wanted if d not in lm.NO_US_LABEL]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(label_for, d, args.cache, args.offline): d for d in todo}
        for done, future in enumerate(concurrent.futures.as_completed(futures), 1):
            drug, label = futures[future], future.result()
            if label is None:
                missing.append(drug)
            else:
                labels[drug] = label
            status = f"label {label.effective}" if label else "no usable label"
            print(f"[{done}/{len(todo)}] {drug}: {status}", flush=True)

    snapshot = lm.build_snapshot(
        labels,
        built=datetime.now(UTC).date().isoformat(),
        source_note=(
            "Mentions of other drugs in the Drug Interactions section of each drug's newest "
            "single-ingredient FDA prescription label. Not a complete check, not a severity "
            "rating, not reviewed by a pharmacist unless the project says so."
        ),
    )
    meta = snapshot["meta"]
    print(f"\nlabels read: {meta['drugs_read']}   mentions: {meta['mentions']}")
    print(f"no usable label ({len(missing)}): {', '.join(missing) or 'none'}")
    unsupported = unsupported_curated(snapshot)
    print(f"curated pairs with no label mention: {len(unsupported)} of {len(kb.INTERACTIONS)}")
    for a, b in unsupported:
        print(f"   {a} + {b}")
    for path, sample in ((args.review_sample, True), (args.review, False)):
        if path:
            print(f"review file ({write_review(path, snapshot, sample=sample)} rows): {path}")
    if args.dry_run:
        return 0
    write_snapshot(OUT, snapshot)
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
