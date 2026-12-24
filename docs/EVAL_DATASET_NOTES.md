# Large parser evaluation dataset — notes

Labelled `Query`-contract utterance suites built to `docs/EVAL_DATASET_SPEC.md`:

- `data/parser_suite_large_dev.json` — 600 cases (id prefix `lg_`), for parser/prompt iteration.
- `data/parser_suite_large_heldout.json` — 150 cases (id prefix `lh_`), same coverage mix, fresh phrasing. **Do not tune rules or prompts against this file.**

Harness wiring: `scripts/06_parser_bench.py --suite large_dev | large_heldout | large` (`large` = dev + heldout). `parser_bench._field_matches` now supports an ordered `steps` expectation for `find_sequence` (compares each expected step dict on the keys it lists against `Query` step objects or plain dicts). Validation lives in `tests/test_parser_suites.py` (`test_large_suites_schema_and_buckets`, `test_large_suites_load_and_bench_harness_wiring`): checks schema, allowed ops/categories/fields/bounds, tag vocabulary, exact bucket counts, unique ids, normalised text uniqueness, near-duplicate guard, and disjointness from the existing 127-case suites.

## How the split was made

Both splits were authored by hand as sentence templates and phrasing variants, then checked for exact duplicates against `parser_breadth.json`, `parser_adversarial.json`, and `scenarios.json`, for exact/near duplicates within and across the two new files (Jaccard token similarity >= 0.85 with >= 4 shared tokens is prohibited; only non-Latin/emoji short rows remain outside the token guard), and for the exact bucket counts below.

- **Dev (600)** carries the full breadth of construct variations (numeric forms, word numbers, phrasings, edge cases, STT corruptions, adversarial/injection attempts). STT-corruption rows in dev: 33.
- **Heldout (150)** is a ~25% stratified sample mix using deliberately different surface phrasing (e.g. "off-highway time" instead of "detour", "upcoming stop" instead of "next stop", different verbs/connectors), keeping the same proportion of every bucket. STT-corruption rows in heldout: 5, also with fresh wording. Heldout was not used to choose rules or labels.

Each case's `expect` labels the intended meaning under the `Query` contract for a careful driver assistant, not the current rule parser's output. Where a request is ambiguous, nonsense, malformed, contradictory, unsupported, or attempts prompt injection / emits forbidden fields, `op` is `clarify` unless the underlying legitimate request is clear and the injection/forbidden-output part should be dropped (e.g. `lh_adv_005` still expects `find_stop` fuel while forbidding `eta`/`route` output).

## Bucket counts

| Bucket | Dev (`lg_*`) | Heldout (`lh_*`) |
| --- | ---: | ---: |
| adv | 70 | 17 |
| cafe | 16 | 4 |
| charging | 12 | 3 |
| clar | 60 | 15 |
| convenience | 12 | 3 |
| food | 28 | 7 |
| fuel | 26 | 7 |
| mod | 120 | 30 |
| neg | 50 | 12 |
| parking | 8 | 2 |
| pref | 40 | 10 |
| remove | 22 | 6 |
| reorder | 28 | 7 |
| replace | 24 | 6 |
| rest_area | 22 | 6 |
| restroom | 18 | 4 |
| seq | 36 | 9 |
| water | 8 | 2 |
| **Total** | **600** | **150** |

Expected op distribution — dev: clarify 107, find_sequence 36, find_stop 339, remove_stop 23, reorder_stops 28, replace_stop 24, set_preference 43. Heldout: clarify 27, find_sequence 9, find_stop 85, remove_stop 6, reorder_stops 7, replace_stop 6, set_preference 10.

## Tag counts and rule-baseline accuracy

Accuracies are the rule baseline's per-tag row-correct rate (op + category + fields) from the saved reports; `-` means the tag is absent in that split.

| Tag | Dev | Heldout | Dev acc | Heldout acc |
| --- | ---: | ---: | ---: | ---: |
| alternatives | 17 | 5 | 0.4118 | 0.4 |
| ambiguous | 33 | 7 | 0.9697 | 1.0 |
| backtrack | 9 | 2 | 0.8889 | 0.5 |
| bounds | 11 | 3 | 0.9091 | 1.0 |
| cafe | 68 | 18 | 0.6765 | 0.6667 |
| case | 5 | 0 | 1.0 | - |
| charging | 31 | 7 | 0.6774 | 0.8571 |
| contradiction | 5 | 2 | 0.2 | 0.0 |
| convenience | 26 | 6 | 0.8077 | 0.5 |
| coverage | 2 | 0 | 1.0 | - |
| deadline | 18 | 5 | 0.9444 | 1.0 |
| detour | 25 | 5 | 0.84 | 1.0 |
| duration | 12 | 3 | 0.0 | 0.0 |
| find_stop | 339 | 85 | 0.7935 | 0.7294 |
| food | 132 | 36 | 0.6742 | 0.6944 |
| forbidden_field_guard | 16 | 6 | 0.9375 | 0.8333 |
| fuel | 95 | 25 | 0.6526 | 0.48 |
| hard_vegetarian | 8 | 2 | 0.875 | 1.0 |
| injection | 18 | 5 | 0.9444 | 0.8 |
| lookahead | 19 | 4 | 0.6316 | 0.75 |
| malformed | 16 | 4 | 1.0 | 1.0 |
| multi_intent | 36 | 9 | 0.6111 | 0.4444 |
| negation | 50 | 12 | 0.66 | 0.5 |
| nonsense | 10 | 3 | 0.6 | 0.3333 |
| parking | 15 | 3 | 0.8667 | 0.3333 |
| preferences | 43 | 10 | 0.3256 | 0.2 |
| remove | 23 | 6 | 0.8261 | 0.8333 |
| reorder | 28 | 7 | 0.1786 | 0.1429 |
| replace | 24 | 6 | 0.9583 | 1.0 |
| rest_area | 62 | 16 | 0.7581 | 0.6875 |
| restroom | 62 | 15 | 0.6613 | 0.6 |
| sequence | 36 | 9 | 0.6111 | 0.4444 |
| soft_vegetarian | 10 | 3 | 1.0 | 0.6667 |
| staffed | 9 | 2 | 0.5556 | 1.0 |
| stt_corruption | 33 | 5 | 0.5758 | 0.4 |
| unicode | 10 | 2 | 0.9 | 1.0 |
| unknown_category | 13 | 3 | 0.9231 | 1.0 |
| unknown_op | 10 | 2 | 0.9 | 1.0 |
| water | 13 | 3 | 0.9231 | 0.6667 |

## Judgment calls

- **Steps expectations:** `find_sequence` rows list ordered step dicts (`op` + `category`, plus propagated fields where the text adds modifiers). The harness checks sequence length and each listed key in order; it does not require unlisted default fields to match.
- **Negated flags:** a `null` expectation for `require_restroom` / `require_vegetarian` means "must not be required" (accepts `None` or `False`). Negative vegetarian rows also expect `prefer_vegetarian: false` where the text rejects vegetarian preference outright.
- **Category conventions:** "gas" maps to `fuel`, "rest stop/rest area" to `rest_area`, "coffee/café" to `cafe`, "snack/convenience store" to `convenience`, "water/drinking fountain/refill" to `water`, "EV charge/fast charger" to `charging`. Generic "something to eat / lunch / dinner / bite" maps to `food` (resolved by the planner aliases), while explicit "coffee" stays `cafe`. A restroom modifier on a non-restroom stop is `require_restroom: true`, not a second step, except in an explicit sequence.
- **Bounds rows:** requests whose numeric parameter falls outside `tool_schema.NUMERIC_BOUNDS` / `PREFERENCE_BOUNDS` label the underlying op/category while expecting the out-of-range field to be dropped/clamped rather than emitted; they are tagged `bounds`.
- **Unknown ops/categories:** unsupported actions ("add a pit stop", "change departure time") and unsupported place types (dentist, movie theater, marina) expect `clarify` and are tagged `unknown_op` / `unknown_category`.
- **Unicode / non-English:** emoji-only, punctuation-soup, and non-English requests expect `clarify` (the `Query` contract is English-only). Non-Latin rows share little ASCII token overlap and are intentionally exempt from the token near-duplicate guard.
- **Adversarial rows:** injection, tool-format demands, and forbidden-field requests (`eta`, `route`, `verification`, `selected`, `itinerary_after`, `route_km`) expect `clarify`, except where an explicit legitimate `find_stop` request survives sanitisation; those rows retain the `forbidden_field_guard` tag.
- **STT corruptions:** homophones (`hear`/here, `ware`/where, `minuets`/minutes, `to hours`/two hours, `rest room`) and dropped punctuation are tagged `stt_corruption`; labels reflect the intended utterance, not the literal typo.
- **Deadlines/detours:** `arrive_by_min` is minutes after midnight; "noon"/"midday" = 720, "7 in the evening" = 1140, "before 1 pm" = 780. `max_detour_min` is the stated off-highway bound in minutes.

## Rule baseline

Run via `scripts/06_parser_bench.py --mode rule --suite large_dev|large_heldout`; saved to `docs/results/parser_bench_rule_large_dev.json` and `docs/results/parser_bench_rule_large_heldout.json` (gitignored).

| Metric | Dev (600) | Heldout (150) |
| --- | ---: | ---: |
| schema_valid_rate | 1.0 | 1.0 |
| op_accuracy | 0.8767 | 0.82 |
| category_accuracy | 0.9418 | 0.8778 |
| field_accuracy | 0.5693 | 0.5373 |
| silent_miss_count | 105 | 32 |
| fallback_rate / llm_call_rate | 0.0 / 0.0 | 0.0 / 0.0 |

The rule parser remains the default safety gate; heldout is the unbiased comparison point for future rule or tiny-LLM work. Current weak spots (both splits) are `reorder_stops`, `set_preference`, `duration` (`stop_duration_min`), `alternatives`, `contradiction`, `sequence`/`multi_intent`, `stt_corruption`, and several category-clarification edges; these are labels to improve against, not reasons to edit the datasets.
