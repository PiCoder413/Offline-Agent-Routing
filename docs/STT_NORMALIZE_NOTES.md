# STT transcript normalization notes

Status: implemented as a standalone, pure-Python module
(`src/roadtrip/stt_normalize.py`) with tests in `tests/test_stt_normalize.py`.
**Not wired into the parser, loop, or voice path yet** (see "Wire-up plan"
below). No existing files outside this feature were modified.

## Purpose

The deterministic rule parser is the safety gate. Vosk small English transcripts
on synthetic speech still lose task intent at 5.7% WER clean and 12.0% at 5 dB
SNR (`docs/VOICE_FEASIBILITY.md`, `docs/results/voice_bench.json`): 8 / 14 / 16
of 50 instructions change their parsed meaning at clean / 10 dB / 5 dB. Most
damage comes from a small set of repeatable corruptions:

- single-word homophones: `gas -> guess`, `stop -> stuff/stamp`, `to -> two/to`,
  `no -> know`, `here -> hear`, `where -> ware`, `break -> brake`, `route -> root`;
- dropped apostrophes (`dont`, `doesnt`) and dropped commas that let the
  parser's negation spans swallow the next clause;
- compound-word splits (`rest room`, `mini-mart -> minimum art`, `EV -> any be`);
- `ahead -> a head`, `before -> be for`, `within -> with and / with in`.

`normalize_transcript(text)` repairs the safe, unambiguous subset of these before
the rule parser runs. It is deterministic, offline, side-effect free, idempotent,
and replaces no other file.

## API

```python
from roadtrip.stt_normalize import normalize_transcript, list_rules

clean = normalize_transcript(raw_stt_text)
clean = normalize_transcript(raw_stt_text, disabled_rules=["guess_station_gas"])
rules = list_rules()  # [{"name": ..., "description": ...}, ...] in order
```

- `normalize_transcript(text, *, disabled_rules=None) -> str`
  - Empty input, whitespace-only input, and `None` return `""`.
  - Non-string input raises `TypeError`; unknown rule names raise `ValueError`.
  - Idempotent: `normalize_transcript(normalize_transcript(t)) == normalize_transcript(t)`.
- `list_rules()` returns the 36 rule names and descriptions in application order.
- Disabling every rule returns the input verbatim (including original whitespace),
  which is used by the test suite to prove each rule works independently.

## Rule table (36 rules, applied in this order)

| # | Rule name | Change | Provenance / guard |
|---:|---|---|---|
| 1 | `whitespace_unicode` | Curly quotes `’ ‘` -> `'`, en/em dashes `– —` -> `-`; collapse runs of whitespace; trim. | Parser `_normalize` does similar; preserves punctuation and word boundaries. Does not remove commas/dashes. |
| 2 | `contraction_apostrophes` | `dont -> don't`, `doesnt -> doesn't`, `didnt`, `isnt`, `arent`, `wasnt`, `werent`, `hasnt`, `havent`, `hadnt`, `wouldnt`, `couldnt`, `shouldnt`, `cant`, `wont`, `wheres`, `whats`, `thats`, `im`, `ive`, `youre`. | Dropped punctuation breaks parser negation patterns (`don't`-only). Excludes ambiguous `its`, `well`, `were`. |
| 3 | `rest_room_compound` | `rest room` -> `restroom`. | `lg_mod_003`, task example. Does **not** touch `rest stop`/`rest area` (different category `rest_area`). |
| 4 | `bathroom_compound` | `bath room` -> `bathroom`. | Common STT split; same category guard as #3. |
| 5 | `washroom_compound` | `wash room` -> `washroom`. | Common STT split. |
| 6 | `too_let_toilet` | `too-let` / `too let` -> `toilet`. | `lg_restroom_008` ("Need to use the too-let"). |
| 7 | `mini_mart_compound` | `mini mart` / `minimart` -> `mini-mart`. | `VOICE_FEASIBILITY` compound-word split. |
| 8 | `minimum_art_minimart` | `minimum art` -> `mini-mart`. | `VOICE_FEASIBILITY` b_conv_01 ("at a minimum art"). |
| 9 | `guess_station_gas` | `guess station` -> `gas station`. | `lg_fuel_003`, clean b_fuel_01. |
| 10 | `guess_after_request_verb_gas` | `get/gets/getting/need/needs/want/wants/nearest/find/grab/buy/out of/ran out of/for/with guess` -> `... gas`. | Voice bench clean/10 dB/5 dB "get guess", "we need guess", "nearest guess". Leaves standalone "make a guess"/"I guess" alone. |
| 11 | `just_guess_ending_gas` | Sentence-final `just guess` -> `just gas`. | Voice bench b_neg_02. Guarded to end-of-string/punctuation. |
| 12 | `be_for_before_temporal` | `be for` -> `before` only before a clock/number-word/noon/midday/part-of-day. | `lg_mod_037` "gas be for 2 pm". Leaves "will be for lunch". |
| 13 | `comes_be_for_before` | `comes be for` -> `comes before`. | `lg_reorder_003` "coffee comes be for fuel". |
| 14 | `a_head_ahead` | `a head` -> `ahead` only at end of sentence or before a small preposition/conjunction set. | `lg_mod_081`, `lg_remove_004`. Leaves "a head injury"/"a head start". |
| 15 | `with_and_within` | `with and` / `with in` -> `within` only before a number/number word/`half`. | Voice bench `food_tight_detour_half_min` ("with and zero point five", "with in zero point five"). Leaves normal "with and without". |
| 16 | `eye_five_interstate` | `eye five` / `i five` / `eye 5` / `i 5` -> `I-5`. | Task example; Vosk spells out `I-5` as "eye five". Existing `I-5` untouched. |
| 17 | `next_stuff_stop` | `next stuff` -> `next stop`. | Voice bench remove_stop / replace_stop (`stop -> stuff` at 10/5 dB). |
| 18 | `gas_stuff_stop` | `gas stuff` -> `gas stop`. | Voice bench b_reo_01 at 10/5 dB. |
| 19 | `food_stamp_stop` | `food stamp` -> `food stop`. | Voice bench b_reo_01 (`stop -> stamp`). Does not touch postage-stamp usage. |
| 20 | `coffee_chop_shop` | `coffee chop(s)` -> `coffee shop`. | `lg_replace_002`. |
| 21 | `refeel_refuel` | `refeel` -> `refuel`. | `lg_fuel_002` ("refeel before getting back on the interstate"). |
| 22 | `hear_here_context` | `around/over/right/from/come/get/bring hear` -> `... here`. | `lg_food_002` ("lunch around hear"). Leaves "hear me"/"I can hear". |
| 23 | `ware_where_context` | `ware` -> `where` only before a pronoun/auxiliary/`the/a/an`. | `lg_food_013` ("ahead ware we can eat"). Word boundaries leave `software`/`warehouse` alone. |
| 24 | `minuets_minutes` | `minuets` -> `minutes`. | `lg_mod_020`, `lg_pref_001`. |
| 25 | `minits_mins_minutes` | `minits` / `minuts` -> `minutes`. | `lg_mod_053`, `lg_neg_047`. |
| 26 | `every_to_two` | `every to hours/minutes/mins/days` -> `every two ...`. | `lg_pref_002` ("every to hours"). |
| 27 | `know_restroom_no` | `know restroom needed/required/necessary` -> `no restroom ...`. | Voice bench b_neg_01 ("find a gas station know restroom needed") — restores lost negation cue. Other `know` untouched. |
| 28 | `from_know_from_now` | `from know` -> `from now`. | Voice bench b_pref_02 at 10/5 dB. |
| 29 | `negation_clause_comma` | Insert comma after an explicitly negated object (`don't/do not/doesn't/never need/want/require ... restroom/coffee/parking/...`) when followed directly by a clause starter (`just/instead/find/get/we/i/us/...`). | Voice bench b_neg_02/b_neg_08 with dropped commas. Stops parser negation spans at the clause boundary; idempotent because the insert is a comma. |
| 30 | `negation_not_looking_comma` | Insert comma after `not/isn't/aren't looking for/interested in/after <object>` before a clause starter. | Voice bench b_neg_05 ("we're not looking for parking we need gas"). |
| 31 | `comming_coming` | `comming` -> `coming`. | `lg_rest_area_002`. |
| 32 | `take_a_brake_break` | `take a brake` -> `take a break`. | `lg_rest_area_022`. Leaves vehicle `brake`/parking brake alone. |
| 33 | `exxit_exit` | `exxit(s)` -> `exit(s)`. | `lg_parking_005` ("next exxit"). |
| 34 | `root_route_context` | `along/on/off/down the root` -> `... the route`. | `lg_water_003` ("along the root"). Leaves "root cause"/tree root. |
| 35 | `opshuns_options` | `opshuns` -> `options`. | `lg_mod_065`. |
| 36 | `ellectric_electric` | `ellectric` -> `electric`. | `lg_charging_004`. |

## What is intentionally **not** rewritten

- `EV -> any be` / `EV -> any v`: the parser already detects the category from
  `charging`/`charger`, and rewriting `any be` globally is unsafe ("any be" can
  be normal English). Left as a limitation; a targeted `any be charging` ->
  `EV charging` rule could be added if measured failures persist after wiring.
- `stop -> start` (`please stop every ...` -> `the start every ...`), `remove ->
  nouvelle`, `replace -> the`, `swap -> what`, `switch -> which`, `eat ->
  tweet`: these are noise-level substitutions with no unambiguous deterministic
  context, and rewriting them risks changing intent. They should be handled by
  `clarify`/`repeat that` or the tiny-LLM `rule_first` rescue, not this module.
- `gets` in "just gets": left unchanged (ambiguous verb form); `just guess` is
  handled only at sentence end.
- `well` -> `we'll`: ambiguous with the discourse marker "well"; not rewritten.
- `its` -> `it's`, `were` -> `we're`: ambiguous; not rewritten.
- `to hours` outside `every to ...`: could be legitimate "from 4 to hours"? kept
  narrow.
- `no restroom needed` from `no` + "now": only the measured `know restroom
  needed/required/necessary` form is rewritten.

## Limitations and safety properties

- **Idempotent**: every rule's output does not re-trigger itself or a later rule
  (tested over all rule cases and pipeline samples).
- **Context guarded**: no homophone is replaced globally; ambiguous common words
  (`guess`, `hear`, `ware`, `brake`, `root`, `be for`, `a head`, `just`, `know`,
  `stuff`, `stamp`) only fire in the documented multi-word context.
- **Category boundaries preserved**: `rest room` -> `restroom` while `rest stop`
  and `rest area` are untouched.
- **Negation preserved**: apostrophes are restored, `know restroom needed` is
  repaired, and missing clause commas are restored before positive follow-up
  clauses. The test suite verifies the parser's `require_restroom` /
  `require_vegetarian` flags stay unset for the measured negation examples.
- **No punctuation removal**: punctuation stripping is left to the parser's
  `_normalize`; this module only adds a comma where a negation span would
  otherwise cross a clause boundary.
- **Case is preserved** outside rewritten spans; replacements emit lowercase
  except canonical `I-5`. The rule parser lowercases anyway.
- **Not a replacement for parser hardening.** It complements the existing
  parser/rule-first rescue; the parser remains the safety gate and still
  returns `clarify` on low-confidence input.

## Wire-up plan (for the main chat, later — not done here)

1. **Voice path (`src/roadtrip/voice.py` / future loop voice adapter):** apply
   `normalize_transcript()` to `STTResult.text` immediately after
   `VoskSTTBackend.transcribe()` (and any platform STT backend), before the
   transcript enters `handle_turn` / the parser. Keep the raw transcript in the
   turn log for debugging/benchmarking.
2. **Loop path (`src/roadtrip/loop.py`):** if the loop can accept raw STT text
   directly, normalize at the single entry point (`handle_turn` and pending
   answer handlers) before `_decompose_queue` / `engine.parse`, so queue clauses
   and pending answers get the same treatment. Alternatively normalize once at
   the STT boundary and leave the loop untouched.
3. **Do not wire into `rule_parse` / `parser.py` itself**, because typed text
   and tests already enter the parser clean; applying normalization there would
   mix STT concerns into the deterministic parser and change existing input
   handling.
4. **Measure after wiring** with `scripts/09_voice_bench.py` (re-run the 50-clip
   bench or replay saved transcripts from `voice_bench.json`) and compare op /
   category / field accuracy and `intent_changed` counts. Track each rule's
   contribution by passing `disabled_rules` in an ablation harness.
5. **If a measured failure remains**, add one narrow, context-guarded rule with
   a test and a row in the table above rather than broadening existing rules.

## Tests

`tests/test_stt_normalize.py` covers:

- each of the 36 rules in isolation (all other rules disabled);
- registry stability (36 unique rule names, descriptions present) and a guard
  that every rule has at least one isolated test case;
- full-pipeline measured examples (voice bench clean/10 dB/5 dB and large-dev
  `stt_corruption` rows);
- idempotence over every rule case and pipeline sample;
- non-interference on clean sentences and ambiguous-word traps (`make a guess`,
  `hear me`, `software`, `a head injury`, `brake the car`, `root cause`, `rest
  stop`, `rest area`, `take a break`, `be for lunch`, etc.);
- negation preservation including parser-flag checks for restored commas and
  `know restroom needed`;
- no-op/empty inputs, `disabled_rules` behaviour, unknown-rule `ValueError`,
  non-string `TypeError`.
