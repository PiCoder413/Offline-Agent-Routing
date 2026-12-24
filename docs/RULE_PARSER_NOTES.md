# Rule parser improvements (deterministic parser, zero-LLM)

Scope: `src/roadtrip/parser.py`, regression coverage in `tests/test_parser.py`.
The parser stays deterministic and zero-LLM; it still returns `clarify` on genuine
ambiguity, prompt injection, malformed text, contradictions, booking requests and
forbidden/planner-internal fields. No LLM, planner, simulator, schema, dataset or
benchmark-harness files were modified for this work.

Reports:

- Baseline dev report (pre-change): `docs/results/parser_bench_rule_large_dev.json`
- Dev report (post-change): `docs/results/parser_bench_rule_large_dev_e.json`
- Heldout report (one-time, post-change): `docs/results/parser_bench_rule_large_heldout_e.json`

## Large dev before / after

Suite: `large_dev` (600 cases), mode `rule`, simulator checks on.

| Metric | Before | After |
| --- | ---: | ---: |
| Schema-valid | 1.0000 | 1.0000 |
| Op accuracy | 0.8767 | 0.9967 |
| Category accuracy | 0.9418 | 0.9972 |
| Field accuracy | 0.5693 | 0.9925 |
| Silent misses | 105 | 1 |

Remaining dev mismatches are deliberate legacy-compatibility boundaries (see
"Legacy compatibility tradeoffs"): `lg_fuel_008`, `lg_pref_017`, `lg_pref_027`.
All other dev rows match op, category and expected fields.

### Dev per-tag accuracy

Accuracy is per-row all-checks (`op` + `category` where expected + checked fields).

| Tag | Total | Before | After |
| --- | ---: | ---: | ---: |
| alternatives | 17 | 0.4118 | 1.0000 |
| ambiguous | 33 | 0.9697 | 1.0000 |
| backtrack | 9 | 0.8889 | 1.0000 |
| bounds | 11 | 0.9091 | 1.0000 |
| cafe | 68 | 0.6765 | 1.0000 |
| case | 5 | 1.0000 | 1.0000 |
| charging | 31 | 0.6774 | 1.0000 |
| contradiction | 5 | 0.2000 | 1.0000 |
| convenience | 26 | 0.8077 | 1.0000 |
| coverage | 2 | 1.0000 | 1.0000 |
| deadline | 18 | 0.9444 | 1.0000 |
| detour | 25 | 0.8400 | 1.0000 |
| duration | 12 | 0.0000 | 1.0000 |
| find_stop | 339 | 0.7935 | 0.9971 |
| food | 132 | 0.6742 | 1.0000 |
| forbidden_field_guard | 16 | 0.9375 | 1.0000 |
| fuel | 95 | 0.6526 | 0.9895 |
| hard_vegetarian | 8 | 0.8750 | 1.0000 |
| injection | 18 | 0.9444 | 1.0000 |
| lookahead | 19 | 0.6316 | 1.0000 |
| malformed | 16 | 1.0000 | 1.0000 |
| multi_intent | 36 | 0.6111 | 1.0000 |
| negation | 50 | 0.6600 | 1.0000 |
| nonsense | 10 | 0.6000 | 1.0000 |
| parking | 15 | 0.8667 | 1.0000 |
| preferences | 43 | 0.3256 | 0.9535 |
| remove | 23 | 0.8261 | 1.0000 |
| reorder | 28 | 0.1786 | 1.0000 |
| replace | 24 | 0.9583 | 1.0000 |
| rest_area | 62 | 0.7581 | 1.0000 |
| restroom | 62 | 0.6613 | 1.0000 |
| sequence | 36 | 0.6111 | 1.0000 |
| soft_vegetarian | 10 | 1.0000 | 1.0000 |
| staffed | 9 | 0.5556 | 1.0000 |
| stt_corruption | 33 | 0.5758 | 1.0000 |
| unicode | 10 | 0.9000 | 1.0000 |
| unknown_category | 13 | 0.9231 | 1.0000 |
| unknown_op | 10 | 0.9000 | 1.0000 |
| water | 13 | 0.9231 | 1.0000 |

## Main behavior changes

- **Transcript normalization before parsing**: `parse()` runs
  `stt_normalize.normalize_transcript(text)` first, then punctuation/number-word
  normalization. `raw_text` preserves the original utterance.
- **Early clarify guards**: empty input, repeated `?`/malformed punctuation,
  non-Latin scripts, emoji/symbol soup, prompt-injection phrasing, booking/reservation
  requests, open/closed and meat/vegetarian contradictions, same-category
  contradictions, and explicit forbidden planner-internal field payloads clarify
  instead of guessing.
- **Preferences**: cue-gated (`remember`, `from now on`, `keep in mind`, `we prefer`,
  etc.) for `stop_every_min`, `default_max_detour_min`, `no_backtrack` and
  `prefer_cluster`, with range checks (out-of-range values dropped). Plain schedule
  talk without a preference cue does not rewrite persistent preferences.
- **Modifiers**: lookahead (`minutes ahead`, `next N minutes/hours`, `next half hour`,
  `within N minutes` unless followed by off/from/of/detour), detour bounds in many
  phrasings (`off the highway`, `detour under/within/max/limit/cap`, `N-minute detour`,
  `don't detour more than N minutes`) with bounds checks, deadline parsing including
  `noon`/`midday`, am/pm, period words and bare clocks (invalid clocks rejected), stop
  duration (`stop/stay/... for N`, `N minutes is enough`, `allow an hour`) bounded to
  1–240 minutes and propagated to sequence steps.
- **Alternatives and staffing**: `at least N other options/choices/...`, multiple /
  several / backup phrasings set `min_alternatives` (bounded 1–10) and cluster
  preference; `staffed`, `attendant`, `on duty`, `getting dark` etc. set
  `prefer_staffed`.
- **Vegetarian**: broader hard overrides (`fully/strictly/100%`, `must serve`,
  `guarantees`, `vegetarian-only`) and negation clearing (`not required`,
  `no need for`, `don't require`, `isn't a requirement`, `doesn't matter`,
  `not a constraint`). Soft preference wording remains soft.
- **Local clause negation**: negated category mentions are skipped when choosing
  the primary category, with clause boundaries on punctuation / `but` / `then` /
  `instead` / `just` / `so`; detour extraction is unaffected.
- **Category synonyms**: added food (`pasta`, `barbecue`, `steakhouse`, `starving`,
  `burrito`, `diner`, `Mexican`, ...), cafe (`mocha`, `flat white`, `caffeine`),
  charging (`supercharger`, `plug in`, `battery top-up`), convenience (`chips`,
  `drinks`, `munchies`; `shop` guarded against coffee/repair), and water/fuel
  fill-up disambiguation (`fill up our water bottles` -> water, `fill up the tank`
  -> fuel); `dog park` is not parking.
- **Precedence and reorder**: before/after/ahead-of relations detected from mention
  positions and relation words; reorder verbs include `rearrange`, `reorder`,
  `put in order`, `sort`, `switch/flip/change the order`, `put/move/place ... before/
  after/ahead of ... stop`, `make X come before/after Y`; single-category reorder
  returns `reorder_stops` with no precedences.
- **Sequences**: 2+ categories with a connector keep mention order; 2 categories
  reverse only with an explicit before/after relation; restroom becomes a sequence
  step only with an ordering cue or 3+ ordered items and is excluded when used as an
  amenity (`with/and restrooms`); steps capped at schema max 6 and all modifiers
  propagate.
- **Replace/remove**: extra remove verbs (`take ... away/off`, `get rid of`,
  `don't need ... stop`, `erase`, `scratch`, `ditch`, `discard`) and JSON-style
  `remove_stop` payloads with a request verb parse as operations; order/reorder
  words guard against misreading order changes as replacement.

## Legacy compatibility tradeoffs

Existing tests in `tests/test_phase2_voice_llm.py` and `tests/test_loop_runtime.py`
require the rule parser to return `clarify` for a few legacy "LLM rescue" phrasings
so the hybrid loop exercises the model path. The parser intentionally leaves these
constructions unparsed by rules:

- Dev rows: `lg_fuel_008` (`We should top off the tank before the long stretch.`),
  `lg_pref_017` (`From now on keep detours under 8 minutes.`),
  `lg_pref_027` (`Keep in mind we'd rather not backtrack.`).
- Breadth rows: `b_fuel_04`, `b_rr_07`, `b_pref_04`, `b_pref_06`.

On compatibility suites: `parser_breadth` is 80/84 under strict row expectations
(only those four legacy rows), `parser_adversarial` is 24/24, and
`tests/test_parser_suites.py` passes (including `--suite all` op-accuracy gate).
Full pytest after these changes: **645 passed**.

## Heldout (run once, not used for tuning)

Suite: `large_heldout` (150 cases), mode `rule`, run once at the end into
`docs/results/parser_bench_rule_large_heldout_e.json`.

| Metric | Value |
| --- | ---: |
| Schema-valid | 1.0000 |
| Op accuracy | 0.9067 |
| Category accuracy | 0.9222 |
| Field accuracy | 0.8358 |
| Silent misses | 12 |

Heldout tag highlights (all-checks accuracy): strong on sequence (9/9), multi-intent
(9/9), remove (6/6), replace (6/6), deadline (5/5), detour (5/5), duration (3/3),
charging (7/7), soft vegetarian (3/3), staffed (2/2), unicode (2/2), malformed (4/4).
Weaker buckets: preferences (0.4000, 10), nonsense (0.3333, 3), backtrack (0.5000, 2),
contradiction (0.5000, 2), alternatives (0.6000, 5), stt_corruption (0.6000, 5),
water (0.6667, 3), parking (0.6667, 3), lookahead (0.7500, 4), fuel (0.8000, 25),
injection (0.8000, 5), forbidden_field_guard (0.8333, 6), convenience (0.8333, 6),
reorder (0.8571, 7), find_stop (0.8706, 85), cafe (0.8889, 18), negation (0.9167, 12),
restroom (0.9333, 15), rest_area (0.9375, 16), food (0.9722, 36).

Field misses reported by the harness cluster in: preference value extraction
(`stop_every_min`, `default_max_detour_min`, `no_backtrack`), one lookahead phrasing,
two alternatives/cluster phrasings, and one precedence pair. No heldout-driven tuning
was performed after this run; this report is the honest generalization snapshot.

## Reproduce

```bash
# dev (reported above)
.venv/bin/python scripts/06_parser_bench.py --mode rule --suite large_dev \
  --out docs/results/parser_bench_rule_large_dev_e.json

# unit + compatibility suites
.venv/bin/pytest -q tests/test_parser.py tests/test_parser_suites.py

# full suite
.venv/bin/pytest -q
```

The heldout command was executed exactly once to produce the report:

```bash
.venv/bin/python scripts/06_parser_bench.py --mode rule --suite large_heldout \
  --out docs/results/parser_bench_rule_large_heldout_e.json
```
