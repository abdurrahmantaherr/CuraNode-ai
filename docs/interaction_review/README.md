# Reviewing the Doctor Assistant's drug-interaction data

**For:** a pharmacist or clinician. **Time:** about 1 to 2 hours for the priority file.
**Data built:** 2026-12-13. **No patient data is in these files**: it is public FDA label text and the
project's own short interaction table.

## What this is

CuraNode-AI has a Doctor Assistant that answers a doctor's questions about one patient's record. When the
doctor asks about drug interactions it uses two sources:

1. A short **curated table** of high-risk pairs, each with a severity (critical / warning). A developer
   wrote it; **no clinician has checked it**.
2. A set of **FDA label mentions**: for each of about 200 common drugs, the program read the "Drug
   Interactions" section of the drug's FDA label and noted every other drug, or drug class, that the label
   names. The doctor is shown *"the FDA label for A mentions B"* with the label's own sentence. A mention
   is **not a severity and not a verdict**, and the assistant never says a combination is "safe".

Matching was done by a program (drug names and a short list of drug classes), so it can be wrong. This
review tells us how often, and which parts to keep.

## What we are asking you to judge

| File section | What to judge |
|---|---|
| **1. Curated pair** | Is the **severity** (critical / warning) right, and is the one-line warning accurate? The same row shows what the FDA labels say about the pair. A row ending `NO LABEL MENTION FOUND` is the one to look at first. |
| **2. Label mention, drug named** | Does the quoted sentence really tell a prescriber to take care when these two drugs are used together? |
| **3. Label mention, reached through a drug class** | The label names a *class* (for example NSAIDs) and the program applied it to a member of that class (the `other_drug`). Is the class a fair description of that drug, **and** does the sentence concern the interaction? These are the most error-prone, so they are sampled most heavily. |

**Columns.** In sections 2 and 3, `drug_1` is the drug whose **label** contains the sentence (`text`) and
`drug_2` is the drug that sentence mentions. In section 1 they are just the two drugs of the pair, in
alphabetical order. `how_found` says whether the drug was named or reached through a class.

## How to mark a row

Fill the last two columns, `reviewer_decision` and `reviewer_comment`:

- **`ok`**: right as it stands.
- **`wrong`**: should not be shown (the sentence is about something else, names a different drug, or the
  severity is wrong). For a curated row, say in the comment what the severity should be.
- **`unsure`**: you would want to look it up.

A short comment helps most when you mark `wrong`.

## The files

- **`1_priority_review_sample.csv` (236 rows): start here.** All 16 curated pairs, plus a **random sample**
  of the label mentions (100 where a drug is named, and 10 from each of the 12 largest drug classes). It is
  a sample, so the share you mark `ok` is a good estimate of the accuracy of the whole set.
- **`2_full_list_all_mentions.csv` (3,131 rows):** every curated pair and every mention, same columns. Only
  if there is time, or for a drug you care about.

Open them in Excel (UTF-8). Please return the **same file** with the last two columns filled in.

## Things to know while reading

- The label text comes from the **US FDA** label of each drug (newest single-ingredient prescription label).
  Pakistani labels may differ.
- Some label text was a **table the label's markup flattened**, so a quote can run two rows together
  ("... Examples quinidine, bupropion ... Monoamine Oxidase Inhibitors ..."). Judge the part about the two
  drugs. A mention from a table where no sentence could be quoted is not in the sample.
- A **missing** mention is not the same as "no interaction". Aspirin, loratadine, fexofenadine and
  chlorpheniramine have no usable label section, so they appear only as the *other* drug.
- Drug classes were applied only to a short list of members (for example "NSAIDs" reaches ibuprofen,
  naproxen, diclofenac, ketorolac, celecoxib, meloxicam, indomethacin and mefenamic acid). Tell us if a class
  should include or exclude a drug.

## What happens with your answers

- Rows marked `wrong` are removed from the data; curated rows get the severity you give.
- If a **class** turns out to be unreliable, the whole class is switched off rather than patched row by row.
- Nothing is shown to doctors as safe or unsafe because of this data. It is a pointer to the label.

Thank you. Questions about the data or how the program matched it: ask the developer who sent you this.
