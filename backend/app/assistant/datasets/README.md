# Interaction snapshot: `fda_label_interactions.json`

What the Doctor Assistant reads when it checks interactions, beside the small curated table in
`knowledge.py`. **It is a list of what FDA drug labels say about other drugs. It is not a severity
rating, not a complete check, and not clinical advice.**

## What it holds

For each drug in `label_mining.DRUGS` that has a US label, the snapshot keeps the date and id of the
label that was read, and every other drug (or drug class) that label's "Drug Interactions" section
names, with the label's own sentence as the evidence:

```json
["lisinopril", "naproxen", "NSAIDs", "In elderly patients, coadministration of NSAIDs ..."]
```

`[label_of, other, via_class, quote]`. `via_class` is empty when the label names the drug itself and
the class name when the drug was reached through a class word ("NSAIDs"). `quote` is empty when the
label gave the drug in a table: the label LISTS it, but a table's figures are not a sentence and are
never quoted.

## Where it comes from

- **Source:** the openFDA drug-label API, `drug_interactions` field of the newest single-ingredient
  *prescription* label of each drug (an over-the-counter label only when no prescription label has the
  section). Structured Product Labeling submitted by manufacturers to the FDA.
- **Licence:** openFDA data is CC0 1.0 (<https://open.fda.gov/license/>), so commercial use is
  allowed. The API's own terms (<https://open.fda.gov/terms/>) say not to rely on it for decisions
  about medical care: this is why the assistant presents these as label mentions to read, never as a
  verdict.
- **Nothing else is sent anywhere:** the build script sends a drug NAME to `api.fda.gov`. The app
  itself never calls openFDA; it only reads this file.

## How a mention is found (`label_mining.py`)

- A sentence that reassures ("no clinically significant interaction", "did not alter", "no dose
  adjustment") is dropped, not turned into a warning, and so is a sentence containing a phrase the
  assistant must never write ("no known interactions", "safe to prescribe").
- A drug is found by its generic name, the US spelling, or a known brand. A class word ("NSAIDs",
  "ACE inhibitors", "statins", ...) reaches the members of that class listed in
  `label_mining.CLASSES`, never the label's own class, and never through a CYP-enzyme class (which
  drug is a "strong CYP3A4 inhibitor" is a judgement for a pharmacist).
- A drug named beats a class; a real sentence beats a table; one mention is kept per other drug.
- Section numbers, bracketed cross-references and double quotation marks are removed so a quote can
  be shown between quotation marks and found word for word in a tool result.

## Known limits

- A label describing an interaction only by a class that is not in `CLASSES`, or in words this matching
  does not catch, produces no mention. **No mention is not "no interaction".**
- A drug whose label was not read (no US label, or not in the list) has data only through other
  labels that name it. A medicine with no data at all is reported as "not checked".
- Matching is by name and class word, not by meaning: a mention can come from a sentence that is about
  something else nearby (the quote is shown so a clinician can judge).
- **Not reviewed by a pharmacist yet.** The package for that review is `docs/interaction_review/`
  (a cover note, a 236-row priority sample and the full list). `--review-sample FILE.csv` and
  `--review FILE.csv` write them.

## Rebuild

```powershell
uv run python backend/ops/scripts/build_label_interactions.py --cache .label_cache --review-sample sample.csv
```

It takes roughly half an hour (about 200 drugs, two or three small requests each). `--offline
--cache .label_cache` rebuilds from the cache with no network, which is how matching changes are
tried. The `built` date in the file's `meta` is the day it was built, and is shown with every answer
that used it.
