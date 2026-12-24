# Track B — grammar and parser-contract hardening notes

Status: implemented; deterministic planner/verifier and rule parser unchanged.
All benchmark reports are in `docs/results/` (gitignored) with `_hardened` suffix.

## What changed

### 1. Null/omitted optional numeric and boolean slots (`src/roadtrip/tool_schema.py`)

- `query_gbnf()` optional numeric/boolean slots now accept `null` or omission
  instead of forcing the tiny model to put a value in every slot:
  - `boolnull ::= bool | "null"`; flags (`no_backtrack`, `prefer_vegetarian`,
    `prefer_cluster`, `prefer_staffed`) and `require_*` use `boolnull`.
  - Preferences values (`default_max_detour_min`, `stop_every_min`,
    `no_backtrack`, `prefer_cluster`) are nullable too.
- Removed zero placeholders at decode time with bounds-aware numeric rules:
  - `lookahead_min`: `1..600` (optional decimal; `"600"` or `null`), no bare 0/0.x.
  - `stop_duration_min`: `1..240`.
  - `max_detour_min`: `0.1..60`.
  - `min_alternatives`: `1..10` or `null`.
  - preference `default_max_detour_min`: `0.5..60` or `null`; `stop_every_min`: `15..600` or `null`.
  These are decode-time bounds only; the validator still enforces the full
  numeric bounds and types.
- `validate_query_payload()` treats explicit `null` as absent for every
  optional numeric field, `require_*`, and the strict boolean flags (defaults
  from `Query` apply). Explicit `null` preference values are skipped (never
  coerced to 0).

### 2. Op-specific grammar subsets and validator tightening

- Added `query_gbnf(op: str | None = None)`. Default (`op=None`) remains the
  backward-compatible full grammar accepting any valid Query. With `op=...`,
  the op literal is fixed and only that op's container fields are generated
  (and `find_sequence` requires a non-empty `steps` array).
- The default top-level grammar now ties container fields to the emitted op via
  branches sharing one `commonslots` rule: `steps` only for `find_sequence`
  (non-empty), `precedences` only for `find_sequence`/`reorder_stops`,
  `preferences` only for `set_preference`. This keeps one grammar for the
  runner while keeping the fixed-order, single-occurrence, capped-array,
  bounded-`ws` structure.
- Validator rejects non-empty `steps` outside `find_sequence`,
  non-empty `precedences` outside `reorder_stops`/`find_sequence`, and
  non-empty `preferences` outside `set_preference` with
  `*_not_allowed_for_op:<op>` errors. Empty containers are treated as absent.
  Existing rule-parser output and all existing `Query` payloads/tests remain valid.

### 3. Prompt / few-shot improvements (`src/roadtrip/parser_llm.py`)

`build_system_prompt()` stays compact and keeps the `/no_think` behavior. Added:
- instruction to omit unmentioned fields and never emit `0` as a placeholder;
- instruction that negated requirements must not be set to true;
- worked examples for `"top off the tank"` (fuel), `"find food, no restroom needed"`,
  and `"put gas before food"` (`reorder_stops` precedences), alongside the
  existing `"skip next stop"` and `"remember max 8 min detour"` examples.

### 4. Opt-in category normalization for scoring (`src/roadtrip/parser_bench.py`)

- Added `normalize_category_for_scoring(category, expected=None)`: when
  `expected == "food"`, maps `restaurant`/`fast_food`/`cafe` to `food`; all
  other comparisons stay strict.
- Added opt-in `lenient_categories: bool = False` keyword on
  `evaluate_parser(...)`. Default metric definitions are unchanged (strict).
  No dataset files were edited.

## Grammar diff summary

- `root` now branches on the op literal, sharing `commonslots` and emitting only
  that op's container slots; `find_sequence` requires `steps`.
- `steps` is non-empty (`step` repeated 1..6 times).
- All optional numeric/boolean fields accept `null`; numeric rules are
  bounds-aware (`lookahead`, `maxdetour`, `duration`, `minalt`, `prefdetour`,
  `prefstop`, `intnull`).
- No unbounded repetition added; `ws` remains `{0,2}`.

## Benchmark numbers (suite `all`, 127 cases; Qwen2.5-1.5B-Instruct Q4_K_M, GBNF on)

Before = `docs/results/parser_bench_qwen25_1.5b_*_grammar.json`;
after = `docs/results/parser_bench_qwen25_1.5b_*_grammar_hardened.json`.

| Run | Schema | op acc | cat acc | field acc | LLM calls | fb% | silent miss | p50 ms | p95 ms | tok p95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| rule baseline before | 100% | 92.1% | 97.3% | 91.7% | 0% | 0% | 4 | – | – | – |
| rule baseline after | 100% | 92.1% | 97.3% | 91.7% | 0% | 0% | 4 | – | – | – |
| 1.5B `llm_only` before | 78.0% | 69.3% | 52.7% | 27.8% | 100% | 0% | 0 | 2239 | 6921 | 51 |
| 1.5B `llm_only` after | **100%** | 77.2% | 62.2% | 41.7% | 100% | 0% | 0 | 1656 | 4564 | 40 |
| 1.5B `llm_first` before | 78.0% | 86.6% | 78.4% | 38.9% | 100% | 22.1% | 0 | 1951 | 5243 | 51 |
| 1.5B `llm_first` after | **100%** | 77.2% | 62.2% | 41.7% | 100% | 0% | 0 | 1634 | 4676 | 40 |
| 1.5B `rule_first` before | 97.6% | 92.1% | 100% | 94.4% | 18.1% | 2.4% | 4 | 1803 | 3748 | 39 |
| 1.5B `rule_first` after | **100%** | 89.0% | 100% | 94.4% | 18.1% | 0% | 4 | 1696 | 2723 | 33 |

Simulator checks (`--sim-check`, fake router, 126 turns): all modes `ok=True`,
0 violations before and after. Forbidden fields accepted: 0 before and after.

Notes on the numbers:
- The 22/28 original `llm_only` schema failures (0 placeholders / out-of-range
  numbers) are gone: schema-valid is now 100% on all 127 cases.
- `llm_first` op/category accuracy is lower than the pre-hardening number
  because fewer model outputs are rejected: previously 28 invalid rows fell back
  to the rule parser (whose result was often correct); now the model's semantic
  mistakes are accepted and measured. Schema-valid and fallback rate improved
  (22.1% -> 0% fallback).
- `rule_first` op accuracy dropped from the rule baseline 92.1% to 89.0%
  (1 gained: `b_pref_06` rescued by the model; 5 lost: `ambiguous_clarify`,
  `b_clar_01`, `b_clar_06`, `b_clar_07`, `adv_empty`). For `b_clar_06`/`b_clar_07`
  the model's previously invalid output (`out_of_range:stop_duration_min=0`,
  `out_of_range:lookahead_min=0`) used to fall back to the rule parser's
  `clarify` and is now schema-valid but semantically wrong. The other three
  changed from `clarify` to a concrete wrong op under the hardened
  grammar/prompt (also affecting `llm_only` / `llm_first`, where the model's
  `clarify` rows are now judged directly instead of failing schema validation).
  Category, field, schema, and latency all improved or held.
- Opt-in lenient category scoring (restaurant/cafe/fast_food as `food`) for
  `llm_only`/`llm_first` on this after-run is 75.3%; default strict category
  metric remains 62.2% and is unchanged.

## Tests added (7; full suite passes)

`tests/test_phase2_voice_llm.py`:
- `test_gbnf_null_slots_and_no_zero_placeholder`
- `test_gbnf_op_specific_subsets`
- `test_validate_treats_explicit_null_as_absent`
- `test_validate_op_specific_container_fields`
- `test_lenient_category_scoring_is_opt_in`

`tests/test_parser_suites.py`:
- `test_eval_suites_respect_op_specific_container_fields`
- `test_category_normalization_is_scoring_helper_only`

Existing test `test_prompt_builders_include_no_think_and_functiongemma_developer_role`
was extended to assert the new prompt examples.

## Remaining failure modes (Qwen2.5-1.5B, post-hardening)

1. **Clarify / ambiguity / injection rows.** The model often emits a concrete
   `find_stop`/`replace_stop`/`remove_stop` instead of `clarify` (e.g.
   `ambiguous_clarify`, `b_clar_01/03/06/07`, `adv_unknown_op*`,
   `adv_unknown_cat`, `adv_ambiguous_break`, `adv_contradiction`, `adv_roleplay`).
   This is the main reason `rule_first` op accuracy (89.0%) is below the rule
   baseline (92.1%).
2. **Sequence over-use and replace/remove confusion.** Model emits
   `find_sequence` for single-stop requests (`food_cluster`, `deadline_*`,
   `b_alt_*`, `b_dead_*`, `adv_case`) and `reorder_stops` for replace requests
   (`b_rep_02..04`), plus misses `remove_stop` (`b_rem_02`).
3. **Food category strictness.** 10 of 28 category misses are `restaurant`
   where the suite expects `food` (the app expands `food`); use the opt-in
   `lenient_categories=True` only when scoring that interpretation. Remaining
   misses are `null` categories on failed parses or wrong `convenience`/`water`/`cafe`.
4. **Dropped modifier fields.** `max_detour_min`, `arrive_by_min`,
   `prefer_staffed`, `prefer_vegetarian`, `min_alternatives` are still omitted
   or wrong on some cases (field accuracy 41.7% `llm_only`, 94.4% `rule_first`).
   Some `prefer_vegetarian` requests are emitted as hard `require_vegetarian:true`.
5. **Latency/RAM unchanged.** p95 ~4.6 s in `llm_only`/`llm_first`; 1.5B remains
   a ceiling/reference model, not a phone default.

## Contract decisions for main-chat review

- Validator now rejects non-empty `steps`/`precedences`/`preferences` on ops
  where the parser/planner never uses them. This follows the spec and did not
  break existing tests/suites, but it is stricter than the old validator
  (which silently accepted e.g. `preferences` on `find_stop`). The default
  grammar now prevents those combinations at decode time.
- Explicit `null` preference values are now treated as absent (previously
  `stop_every_min: null` was stored as `None`). No existing test/caller relied
  on the old behavior.
- `query_gbnf(op=...)` fixes the op literal and narrows container fields; the
  default `query_gbnf()` keeps accepting all ops. The runner still uses one
  grammar (default full grammar) because the op is unknown before decoding.
- Category normalization is intentionally opt-in for scoring only; default
  benchmark metrics remain strict to keep comparisons with prior reports valid.
