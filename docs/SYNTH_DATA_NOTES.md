# Synthetic Utterance → Query Dataset Notes

Deterministic, offline generator for Milestone D LoRA training data:
natural-language road-trip requests paired with the `Query` JSON contract
(`op`, `category`, `fields`). No LLM, network, or runtime code is involved.

- Generator: `scripts/11_synth_dataset.py`
- Tests: `tests/test_synth_dataset.py`
- Output format: JSONL, one record per line, UTF-8

## Why

The existing suites (`data/parser_breadth.json`, `parser_adversarial.json`,
`parser_suite_large_dev.json`, `parser_suite_large_heldout.json`,
`scenarios.json`) are evaluation sets and must stay small and untouched.
Fine-tuning needs more phrasing variety, especially for preferences,
sequences, negation, and STT-like text. This generator produces that data from
templates while keeping labels tied to the intended `Query` contract, not to
the current rule parser's output.

## Usage

```bash
# Default: 1200 rows, seed 20261223, written outside the repo
.venv/bin/python scripts/11_synth_dataset.py

# Custom output file or directory
.venv/bin/python scripts/11_synth_dataset.py --out /tmp/synth.jsonl --count 1200 --seed 20261223
.venv/bin/python scripts/11_synth_dataset.py --out /tmp/synth_dir --count 200 --seed 7
```

- `--out PATH`:
  - ends in `.jsonl` → writes that file and `<stem>_manifest.json` next to it;
  - otherwise treated as a directory → writes `synth_dataset.jsonl` and `manifest.json`.
  - default `~/.cache/roadtrip/synth/` (gitignored, outside the repo).
- `--count` defaults to `1200`; `--seed` defaults to `20261223`.
- `--quiet` suppresses the stdout summary.
- Runs offline in ~3 s for 1200 rows on the dev laptop; deterministic for a
  given `(count, seed)` and existing-suite snapshot.

## Output format

Each line matches the `parser_bench` suite schema:

```json
{
  "id": "syn_fuel_001",
  "text": "Find a gas station up ahead.",
  "expect": {"op": "find_stop", "category": "fuel", "fields": {}},
  "tags": ["find_stop", "fuel"],
  "source": "synthetic_template_v1",
  "note": "optional short explanation for edge rows"
}
```

- `id`: unique, `syn_<bucket>_<nnn>`; stable per bucket before the final
  deterministic shuffle.
- `expect.op`: one of the 7 `ALLOWED_OPS`:
  `find_stop`, `replace_stop`, `remove_stop`, `reorder_stops`,
  `find_sequence`, `set_preference`, `clarify`.
- `expect.category`: one of the 11 `CATEGORIES` (`fuel`, `food`, `restaurant`,
  `fast_food`, `cafe`, `charging`, `convenience`, `restroom`, `rest_area`,
  `parking`, `water`) or `null` when the op has no category
  (`clarify`, `remove_stop`, `set_preference`, and multi-stop ops).
- `expect.fields`: dict with only contract fields (`lookahead_min`,
  `max_detour_min`, `no_backtrack`, `require_restroom`, `require_vegetarian`,
  `prefer_vegetarian`, `min_alternatives`, `prefer_cluster`, `prefer_staffed`,
  `stop_duration_min`, `arrive_by_min`, `precedences`, `preferences`, `steps`).
- `tags`: non-empty list drawn only from the existing tag vocabulary in
  `tests/test_parser_suites.py` (so the synthetic rows can reuse suite tooling).
- `source`: fixed `"synthetic_template_v1"`; `generator_version` in the
  manifest is `synth_v1`.
- `note` (optional): documents the intent of bounds/adversarial/clarify rows.

The manifest records seed, requested/emitted counts, per-bucket, per-tag,
per-op and per-category counts, skipped duplicates, number of existing texts
loaded, `validation: "ok"`, and the output path.

## Buckets and counts (default run: 1200 rows, seed 20261223)

Quotas use largest-remainder allocation over fixed bucket weights; when
`count >= 21` every bucket gets at least one row.

| Bucket | Rows | What it covers |
|---|---:|---|
| `fuel`–`water` (11 category buckets) | 409 total | plain `find_stop` for every category, with openers/suffixes |
| `mod` | 197 | lookahead, detour, deadline, duration, alternatives, staffed, backtrack, soft/hard vegetarian, restroom, combos |
| `pref` | 79 | `set_preference`: stop interval, default detour, no-backtrack, prefer-cluster, combos |
| `replace` | 59 | `replace_stop` |
| `remove` | 47 | `remove_stop` |
| `reorder` | 59 | `reorder_stops` with 1–2 precedence pairs |
| `seq` | 79 | `find_sequence` 2–4 steps, propagated vegetarian/restroom modifiers |
| `neg` | 79 | negated requirements ("no restroom needed", "not vegetarian", ...) |
| `clar` | 79 | ambiguous, malformed, unicode/non-English, empty-like punctuation |
| `adv` | 99 | prompt injection, forbidden-field requests, unknown op/category, nonsense, contradictions, out-of-bounds values |
| `stt` | 59 | STT-style corruption of find_stop / sequence / negation / preference rows |

Category bucket rows (default seed): fuel 40, food 51, restaurant 20,
fast_food 20, cafe 39, charging 32, convenience 32, restroom 39, rest_area 47,
parking 20, water 24.

Op counts: `find_stop` 692, `clarify` 163, `set_preference` 91,
`find_sequence` 89, `reorder_stops` 59, `replace_stop` 59, `remove_stop` 47.
Rows with `category: null` are 452 (multi-stop ops, preference/remove, clarify).

### Modifier coverage

`lookahead`, `detour`, `deadline`, `duration`, `alternatives`, `staffed`,
`backtrack`, `soft_vegetarian`, `hard_vegetarian`, restroom requirements and
`bounds` rows all appear with matching tags. Soft vegetarian requests use
`prefer_vegetarian: true`; hard/vegan wording uses `require_vegetarian: true`.

## Validation guarantees

Every emitted record passes, before it is written:

1. Local schema checks in `validate_record`:
   - unique `id`, non-empty `text`, known `source`, non-empty tags from the
     suite vocabulary;
   - only the 7 allowed ops and 11 allowed categories;
   - only contract fields in `expect.fields` and inside sequence steps;
   - forbidden model fields rejected anywhere, including nested steps and
     preference keys (`detour_min`, `eta`, `route`, `apply`, `itinerary`,
     `verification`, `selected`, `itinerary_after`, ...);
   - type and range checks (`NUMERIC_BOUNDS`, `PREFERENCE_BOUNDS`);
   - `clarify` rows carry no category and no fields; `remove_stop` and
     `set_preference` carry no category; `clarify` expects op only;
   - `steps` only on `find_sequence`; `precedences` only on
     `reorder_stops`/`find_sequence`; `preferences` only on `set_preference`.
2. The real contract validator: `roadtrip.tool_schema.validate_query_payload`
   is called on the reconstructed payload with `raw_text=text`; any error
   aborts generation with a `RuntimeError`.

Any generator bug that would violate the contract fails the run instead of
emitting a bad row. The generator also fails loudly if a bucket exhausts its
template space.

## Deduplication

Read-only scan of the existing data files (`data/parser_breadth.json`,
`data/parser_adversarial.json`, `data/scenarios.json`,
`data/parser_suite_large_dev.json`, `data/parser_suite_large_heldout.json`,
including `setup` strings) seeds a `NearDuplicateGuard`:

- exact match after `normalize_text` (lowercase, whitespace-collapse);
- near-duplicate = token Jaccard >= 0.85 with >= 4 shared tokens (same rule as
  the large-suite guard in `tests/test_parser_suites.py`), only when both
  token sets have length >= 4.

The same guard prevents duplicates within the generated set. Default run:
882 existing texts loaded, 192 candidates skipped as duplicates, 1200 emitted
with 0 duplicates vs existing suites or within the file.

## How it feeds fine-tuning

- Treat each JSONL row as `(prompt_text -> JSON target)` for the parser
  contract. The target object is `expect` (`{"op", "category", "fields"}`);
  do not include `tags`, `note`, `id`, or `source` in training targets.
- Split by `id` prefix or by row into train/val (e.g. 95/5), then keep the
  existing held-out suite (`parser_suite_large_heldout.json`, `scenarios.json`)
  untouched as the final gate.
- When loading, re-run
  `roadtrip.tool_schema.validate_query_payload` on every expected payload — the
  same check the generator already ran.
- Suggested mix: existing dev suites + synthetic rows, keeping the
  `rule_first` architecture unchanged. The rule parser remains the default
  gate; the fine-tuned model is only a candidate generator.
- More data: change `--seed` or `--count`; no repo files are modified.
  Do not add generated JSONL to git; keep under `~/.cache/roadtrip/synth/`.

## Judgment calls

- **Labels follow the contract, not the current rule parser.** Phrases are
  authored from the vocabulary in `docs/EVAL_DATASET_SPEC.md`; no parser
  output is used to derive `expect`.
- **`clarify` policy.** Out-of-contract ops/categories, prompt injection,
  forbidden-field requests, nonsense, contradictions, empty-like fragments and
  non-English/emoji text all expect `clarify` with no fields/category.
- **Bounds rows.** For out-of-range values (lookahead > 600, detour outside
  [0.1, 60], invalid clock times, stop intervals below 15, stop duration
  > 240, alternatives > 10) the expected row keeps the underlying op/category
  and omits the offending field, matching the existing suite convention that
  the contract only carries in-range fields.
- **`restaurant` / `fast_food`.** Only generated with wording that demands the
  exact subtype ("sit-down restaurant, not fast food", "fast-food
  drive-through"); tags use `food` because `restaurant`/`fast_food` are not in
  the existing tag vocabulary.
- **`remove_stop` / `set_preference` category is `null`.** Reorder and
  sequence rows also carry `category: null` since the category lives in
  `precedences`/`steps`.
- **Negation.** "no restroom needed"/"don't want coffee"-style rows expect the
  base op/category with `require_restroom: null` or the positive preference
  flipped, never the negated category.
- **STT rows.** Text-level deterministic, meaning-preserving corruptions
  (homophones, joined/split words, dropped punctuation) generated with a
  seeded RNG. They simulate ASR transcript noise, not audio; numbers and
  category meaning are preserved. STT rows skip neutral English wrappers where
  those would look unnatural.
- **Adversarial wrappers.** Injection and forbidden-field rows use neutral
  prefixes/suffixes ("Urgent:", "For the response,", "Quick note:", etc.) to
  vary surface form without changing intent; all remain `clarify`.
- **Empty text.** A whitespace-only/empty row is not emitted as a fresh case
  because it duplicates the existing `adv_empty` row; empty-like punctuation
  fragments cover that region instead.
- **Determinism.** `random.Random(seed)` drives templates; the output order is
  shuffled with `random.Random(seed ^ 0x5A5A5A5A)` so training batches are not
  bucket-ordered while ids stay stable per bucket.

## Limitations

- Template-based surface variety is finite; phrase banks are broad but not
  exhaustive. Increase `--count`/change `--seed` for more rows, and rely on
  held-out real suites to measure generalization.
- No audio, no model calls, no live data. The generator does not validate that
  an LLM can learn the mapping — only that every row obeys the `Query`
  contract and is distinct from the existing evaluation data.
- Existing suites are read-only inputs; regenerating with new seeds can still
  only dedupe against the files present at run time.
