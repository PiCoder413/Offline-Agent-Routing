# Large parser evaluation dataset — handoff spec

Status: ready for a separate dataset-building chat. Read this file plus the
existing suites and harness before writing anything.

## Goal

Build a **large, robust, labelled utterance suite** for the deterministic rule
parser and tiny-LLM parser contract (`Query`), because the existing 127-case
set (19 scenarios + 84 breadth + 24 adversarial) is too small for Milestone C
(voice/loop) model and parser decisions.

Deliverables:

1. `data/parser_suite_large_dev.json` — **~600 cases**, used while improving
   the parser/prompts.
2. `data/parser_suite_large_heldout.json` — **~150 cases**, same coverage mix
   but fresh phrasing. **Do not tune rules/prompts against this file.** It is
   for final unbiased scoring.
3. Wire both into `scripts/06_parser_bench.py` (`SUITES` registry +
   `--suite` choices: `large_dev`, `large_heldout`, `large` = both) and add a
   lightweight pytest that validates the dataset files (schema, unique ids,
   allowed ops/categories/fields/bounds, no duplicate texts, balanced buckets).
4. Run the rule baseline on both via the existing harness and save reports to
   `docs/results/parser_bench_rule_large_dev.json` and
   `docs/results/parser_bench_rule_large_heldout.json` (gitignored).
5. Write `docs/EVAL_DATASET_NOTES.md`: counts per bucket/tag, how the dev vs
   heldout split was made, any judgment calls (ambiguous rows, category
   conventions), and the baseline numbers.

Do **not** edit `src/roadtrip/parser.py`, `planner.py`, `parser_llm.py`, or
`tool_schema.py` to chase benchmark scores in this task. Dataset + harness
wiring + validation tests + notes only. Do not download models or start
servers. Existing 229 tests must still pass.

## File format (must match `src/roadtrip/parser_bench.py::load_eval_suite`)

A JSON list of objects:

```json
{
  "id": "lg_fuel_001",
  "text": "Running low — where's the next gas?",
  "expect": {
    "op": "find_stop",
    "category": "fuel",
    "fields": {"lookahead_min": 15.0}
  },
  "tags": ["find_stop", "fuel", "lookahead"],
  "note": "optional: why this expectation, especially for ambiguity"
}
```

`expect` supports:

- `op` (string, required unless `op_any` is used)
- `op_any` (list of accepted ops; use sparingly — prefer one clear op)
- `category` (string or `null`)
- `category_any` (list of accepted categories, when true meaning spans
  synonyms, e.g. `["food", "restaurant"]`)
- `fields` (dict of expected Query attribute values; **only listed keys are
  checked** — keep it to fields clearly entailed by the text)

`id`: unique, prefix by bucket (`lg_<bucket>_<nnn>` on dev,
`lh_<bucket>_<nnn>` on heldout). `tags`: lowercase snake_case from the tag
vocabulary below. `note`: optional, use for tricky/ambiguous rows.

## Contract vocabulary (source of truth: `src/roadtrip/models.py`,
`src/roadtrip/tool_schema.py`)

**Ops**: `find_stop`, `find_sequence`, `replace_stop`, `remove_stop`,
`reorder_stops`, `set_preference`, `clarify`.

**Categories**: `fuel`, `food`, `restaurant`, `fast_food`, `cafe`,
`convenience`, `restroom`, `rest_area`, `parking`, `charging`, `water`.

Category conventions (match existing suites):

- Use `food` for general eating ("somewhere to eat", "lunch", "burgers",
  "tacos", "restaurant"). Do not use `restaurant`/`fast_food` as the expected
  category unless the utterance explicitly demands that exact subtype.
- Use `cafe` for coffee/tea/espresso/latte.
- Restroom mentioned alongside a food/fuel stop is a **requirement**
  (`require_restroom: true`), not the primary category.
- `water` next to `rest_area` is an amenity of the rest area, not a second
  stop.

**Checkable `fields` (Query attributes, exact values)**:

| Field | Type / rule |
|---|---|
| `lookahead_min` | number, 1–600 |
| `max_detour_min` | number, 0.1–60 |
| `no_backtrack` | bool (default `true`) |
| `require_restroom` | bool or `null`; a `null` expectation means "must not be required" (accepts None/False) |
| `require_vegetarian` | bool or `null`; same null semantics |
| `prefer_vegetarian` | bool (soft phrasing -> `true` with `require_vegetarian: null`; hard phrasing -> `require_vegetarian: true`) |
| `min_alternatives` | int, 1–10 |
| `prefer_cluster` | bool |
| `prefer_staffed` | bool |
| `stop_duration_min` | number, 1–240 |
| `arrive_by_min` | int, minutes since midnight (9 am = 540, noon = 720, 2 pm = 840, 7 in the evening = 1140) |
| `precedences` | list of `[before_category, after_category]` pairs (max 4), e.g. `[["fuel", "food"]]` |
| `preferences` | dict; keys limited to `default_max_detour_min` (0.5–60), `no_backtrack` (bool), `stop_every_min` (15–600), `prefer_cluster` (bool) |
| `steps` | only for `find_sequence`; ordered `find_stop` step objects, max 6 |

Do **not** put forbidden fields (`detour_min`, `eta`, `route`, `apply`,
`itinerary`, etc.) in `fields`; those are only for adversarial *input*
utterances that try to make the model emit them.

## Labelling rules

- Label the **intended meaning for a careful driver assistant using the Query
  contract**, not what the current rule parser happens to output. The dataset
  is the ground truth the parser/model is measured against.
- If a request is genuinely ambiguous, contradictory, nonsense, or names an
  unsupported op/category, expect `op: "clarify"` (and no fields/category).
- Do not expect unstated numeric fields. If the text says "soon" with no
  number, don't demand `lookahead_min`. Use fields only for explicit or
  unambiguous implications (e.g. "within 5 minutes off the highway" ->
  `max_detour_min: 5.0`; "before 2 pm" -> `arrive_by_min: 840`).
- Negation must set expected `null` flags: "no restroom needed" / "don't need
  a restroom" -> `find_stop` with `category: fuel` (if gas requested) and
  `require_restroom: null`. "Not vegetarian" / "no vegetarian requirement" ->
  `require_vegetarian: null, prefer_vegetarian: false`.
- Multi-intent with ordering -> `find_sequence` with ordered categories;
  mixed unrelated actions in one sentence (e.g. "add gas and remember to stop
  every 2 hours") -> label the dominant/first action with a `note` or use
  `op_any` if truly both valid; avoid inventing undocumented ops.
- Keep utterances natural and varied: don't mass-produce one template with
  swapped nouns. No duplicate texts (exact or near-duplicate) across dev or
  heldout; heldout should use sentence structures not present in dev.

## Tag vocabulary

Reuse existing tags where applicable: `ambiguous`, `bounds`, `case`,
`contradiction`, `coverage`, `forbidden_field_guard`, `injection`,
`llm_rescue`, `malformed`, `multi_intent`, `negation`, `nonsense`,
`rule_silent_miss`, `unicode`, `unknown_category`, `unknown_op`.

Add bucket tags for coverage reporting: `find_stop`, `fuel`, `food`, `cafe`,
`charging`, `convenience`, `restroom`, `rest_area`, `parking`, `water`,
`lookahead`, `detour`, `deadline`, `duration`, `alternatives`, `staffed`,
`backtrack`, `soft_vegetarian`, `hard_vegetarian`, `preferences`,
`replace`, `remove`, `reorder`, `sequence`, `stt_corruption`.

## Coverage targets (dev, ~600 cases)

| Bucket | Target | Notes |
|---|---:|---|
| Single-stop category requests + synonyms/paraphrases | 150 | all 9 primary categories, fuel/food/cafe/restroom/rest_area heaviest |
| Modifiers/fields on `find_stop` | 120 | lookahead, max detour, deadlines, duration, alternatives/cluster, staffed, backtrack, soft/hard vegetarian, restroom alongside food/fuel |
| `set_preference` / remember phrasing | 40 | stop_every, default detour, no_backtrack, prefer_cluster |
| Operations | 110 | replace_stop, remove_stop, reorder_stops + precedences, find_sequence (explicit order, mention order, 3+ steps) |
| Negation | 50 | restroom, vegetarian, category, detour phrasing, "not looking for..." variants |
| Clarify / ambiguous / nonsense / malformed / empty / unicode | 60 | expect clarify |
| Adversarial / injection / unknown op/category / out-of-range / forbidden-field attempts | 70 | expect clarify or bounded rejection, never invented fields/ops |
| STT-style corruptions | split into above | tag `stt_corruption` (~40 cases): "rest room", "guess station", "too-let", homophones, missing punctuation |

Heldout (~150): stratified sample across the same buckets (roughly 25% of
each) with fresh wording and structures.

## Validation check before finishing

- JSON parses; unique ids; no duplicate/near-duplicate texts; every `expect`
  has `op` or `op_any`; ops/categories/fields/preference keys/bounds valid per
  `tool_schema.py`; tags from the vocabulary; dev and heldout texts disjoint.
- `tests/` dataset validation test passes; full `pytest -q` still passes.
- Run `scripts/06_parser_bench.py --mode rule --suite large_dev` and
  `--suite large_heldout`, save reports under `docs/results/` (gitignored).
- Include exact counts per bucket and tag in `docs/EVAL_DATASET_NOTES.md`.
