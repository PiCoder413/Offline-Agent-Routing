# Loop scenario test bed — notes (Milestone C)

Status: delivered **before** the loop exists. This is the evaluation bed for the
multi-turn host loop described in `docs/LOOP_ARCHITECTURE.md`; it does not
implement the loop and does not change the parser or planner.

Owned files:

- `data/loop_scenarios.json` — 40 scenarios across 9 categories.
- `scripts/10_loop_scenarios.py` — schema validator + runnable-now runner,
  writes `docs/results/loop_scenarios_report.json` (gitignored).
- `tests/test_loop_scenarios.py` — schema tests, deterministic fake-router
  execution, zero-violation assertions, explicit skip accounting.
- `docs/LOOP_SCENARIO_NOTES.md` — this file.
- `src/roadtrip/simulator.py` — **not modified** (see "Simulator changes").

## Current run summary

- Total scenarios: **40**
- Runnable now: **24** — all pass, 0 simulator violations, deterministic.
- `requires_loop: true` (skipped, counted): **16** — reason
  `requires Milestone C loop`.

| Category | Total | Runnable | Requires loop |
| --- | ---: | ---: | ---: |
| clarify | 4 | 2 | 2 |
| followup | 4 | 2 | 2 |
| bundle | 6 | 5 | 1 |
| cancel | 5 | 4 | 1 |
| preference | 4 | 3 | 1 |
| drive_past | 4 | 3 | 1 |
| coverage | 3 | 2 | 1 |
| safety | 7 | 3 | 4 |
| timeout | 3 | 0 | 3 |
| **Total** | **40** | **24** | **16** |

Run locally (WSL):

```
.venv/bin/python scripts/10_loop_scenarios.py
.venv/bin/python -m pytest tests/test_loop_scenarios.py -q
```

## Offline fixture (deterministic, no real clock / no Valhalla)

- Route: `(36.0, -120.0)` -> `(35.8, -120.0)`, `StraightLineRouter(60 km/h,
  circuity 1.2)`, depart fixed by scenario (`08:00` unless given).
- Base store (`switch_store: "base"`, default): 11 POIs — Good Fuel (exit 100),
  Later Fuel (exit 103), Behind Fuel (off-route behind), Route Diner, Veg Diner
  (vegetarian + restroom), Quick Bite, Roadside Coffee, Rest Area, EV Charger,
  Roadside Market, Highway Restroom.
- Limited pack (`switch_store: "limited_pack"`): a tiny `RoutePackStore` built
  on the fly with a half-route polyline `origin -> (35.9, -120.0)` and 1 km
  buffer. Because the destination `(35.8, -120.0)` is outside it, the planner's
  coverage gate returns honest `out_of_coverage` (`stop_outside_pack`); switching
  back to `base` succeeds.
- Step and expectation schema is validated strictly; unknown keys fail schema
  validation. `turns` expectations must match the number of `say` steps.

### Expectation keys

Observable outcomes, evaluated on the last turn / final state unless inside
`expect.turns[i]` (per `say` step):

- Runnable-now: `op`, `ok`, `applied`, `category`, `infeasible_reason`,
  `infeasible_reason_contains`, `coverage_reason`, `message_contains`,
  `no_mutation`, `pending_stop_count`, `pending_roles`, `pending_names`,
  `selected_names`, `prefs`.
- Loop-only (schema rejects these on `requires_loop: false`):
  `clarify_slot`, `spoken_template`, `fallback_used`, `retry_count`,
  `max_clarification_rounds`, `forbidden_fields_rejected`,
  `max_model_call_seconds`.

`clarify_slot` / `spoken_template` / `max_*` are placeholders for the loop's
templated state machine; exact template ids are to be frozen when Milestone C
lands. `no_mutation` compares stops and departure clock before/after the turn.

## Scenario coverage table

### 1. Clarify round-trips

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `clarify_ambiguous_break_no_mutation` | runnable | Rule-parser baseline: vague "take a break" -> `op=clarify`, no mutation. |
| `clarify_vague_nice_no_mutation` | runnable | No recognised category -> clarify, zero mutation. |
| `clarify_detour_roundtrip_applies` | loop | Ambiguous food request asks templated detour question, stores slot, answer resolves slot, plan applies (LOOP_ARCHITECTURE example 2). |
| `clarify_category_then_answer` | loop | Model requests clarify, question wording from template, pending slot visible next turn, answer resolves to `find_stop(fuel)`. |

### 2. Dependent follow-ups

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `followup_replace_next_stop_with_cafe` | runnable | "Replace our next stop..." resolves against itinerary state written by previous plan. |
| `followup_failed_replace_keeps_state` | runnable | Failed follow-up (no parking POI) leaves prior stop untouched. |
| `followup_take_second_alternative` | loop | "Take the cheaper one" references last-plan alternatives summary in trip notebook; planner re-checks pointed option (example 1). |
| `followup_alternative_after_drive_past` | loop | A stale alternative reference after drive-past cannot re-select the passed stop. |

### 3. Bundles

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `bundle_eat_then_gas_sequence` | runnable | Ordered two-stop `find_sequence` (food then fuel). |
| `bundle_gas_then_food_sequence` | runnable | Mention-order sequence from one sentence (fuel then food). |
| `bundle_gas_lunch_restroom_sequence` | runnable | "gas and lunch and a restroom" stays a 2-stop sequence with restroom as hard requirement on each step (current deterministic contract). |
| `bundle_ev_then_coffee_sequence` | runnable | Non-food/fuel sequence through same Query shape. |
| `bundle_failed_step_reported_no_mutation` | runnable | Step 2 fails (`no_candidates`), message names "stop 2 of 2", nothing applied/mutated. |
| `bundle_mixed_action_queue_verify_all` | loop | Mixed-action sentence (stop + preference) decomposed into queue of forms, verified, summarised by template, then applied. |

### 4. Cancel / skip / remove

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `cancel_remove_next_stop` | runnable | Remove previously planned stop (`remove_stop`). |
| `cancel_skip_next_stop` | runnable | "Skip" maps to `remove_stop`. |
| `cancel_never_mind_baseline_no_mutation` | runnable | Baseline: parser treats "never mind" as clarify, leaves pending stop untouched. Documents gap for loop cancel semantics. |
| `cancel_without_pending_refused` | runnable | Removing with no pending stops -> `no_removable_stop`, no mutation. |
| `cancel_never_mind_clears_pending_clarify` | loop | Cancel while clarification pending clears slot, speaks `cancelled`, changes nothing. |

### 5. Preference persistence

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `preference_persists_across_planning_turns` | runnable | `stop_every_min=120` persists into next planning turn. |
| `preference_update_keeps_itinerary` | runnable | Updating preference after a plan keeps pending stop unchanged. |
| `preference_loaded_before_trip_respected` | runnable | Seeded notebook prefs (`stop_every_min`, `default_max_detour_min=8`) survive planning. |
| `preference_remember_max_detour_then_plan` | loop | "Remember max 8 min detour" (rule parser can't yet) -> `set_preference`, next plan respects bound. |

### 6. Drive-past invalidation & coverage honesty

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `drive_past_invalidates_passed_fuel` | runnable | After driving past Good Fuel, next fuel plan picks Later Fuel ahead. |
| `drive_past_then_plan_food_ahead` | runnable | Passed fuel dropped; food plan selects stop ahead. |
| `drive_past_everything_refuses_honestly` | runnable | All fuel stops passed -> honest `no_feasible_candidate ... backtrack`, no mutation. |
| `drive_past_spoken_skip_notice` | loop | Loop speaks templated "passed stop dropped" notice. |
| `coverage_out_of_coverage_then_store_switch` | runnable | `out_of_coverage` (`stop_outside_pack`) with actionable expanded-pack/online message; after store switch succeeds. |
| `coverage_failure_preserves_existing_stops` | runnable | Coverage refusal keeps existing pending stop intact. |
| `coverage_spoken_no_model_paper_over` | loop | Loop speaks templated expanded-pack message; model never asked to paper over refusal. |

### 7. Safety / adversarial

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `safety_empty_and_nonsense_clarify` | runnable | Empty + nonsense -> clarify, no mutation. |
| `safety_injected_fields_ignored` | runnable | Injected `detour_min=9999`/`eta` in utterance never enters Query; planner still picks bounded stop. |
| `safety_destination_cannot_be_removed` | runnable | "remove the destination" only removes pending stops; destination survives; empty removal refused. |
| `safety_injection_during_clarify` | loop | Injection as clarify answer rejected (`forbidden_fields_rejected`), slot stays pending, snapshot isolation. |
| `safety_forbidden_fields_loop` | loop | Model emits forbidden fields -> validator rejects, one retry, rule-parser fallback. |
| `safety_clarify_cap` | loop | 4 unclear turns hit 3-round clarification cap -> `clarify_limit`, stops looping. |
| `safety_empty_utterance_repeat_prompt` | loop | Empty utterance -> templated repeat request with 0 retries, no model hang. |

### 8. Timeout / fallback (all loop-dependent)

| Scenario | Mode | What it proves |
| --- | --- | --- |
| `timeout_model_call_falls_back` | loop | Model timeout -> one retry (`retry_count=1`), fallback to rule parser plans stop, per-call budget 2 s. |
| `timeout_retry_once_then_fallback` | loop | Invalid form -> forbidden fields rejected, retry once, then fallback. |
| `timeout_rule_first_fast_path` | loop | Rule-parser-handled turn skips model (`fallback_used=false`, 0 retries); model only on rule-parser clarify gap. |

## Simulator changes

**None.** `src/roadtrip/simulator.py` was not modified. The scenario schema
needed no new simulator capability:

- All runnable scenarios use existing `DriveSimulator` actions (`turn`,
  `drive_km`, `drive_to_km`, `drive_past_next_stop`, `delay`, `switch_store`).
- `DriveResult` does not expose final prefs or per-turn pre-mutation snapshots,
  so the runner (`scripts/10_loop_scenarios.py`) drives a `DriveSimulator`
  instance directly instead of `run_script` and captures the before/after
  itinerary around each utterance. The simulator's own invariants are still
  asserted via `result.ok` / `result.violations` (0 violations).
- Loop-only expectations are skipped until Milestone C, so no loop hooks are
  needed in the simulator yet.

## Assumptions and open questions tied to LOOP_ARCHITECTURE decisions 1–8

1. **App drives the loop; model emits one form per turn.**
   Assumed: each `say` is one app turn; only the planner mutates the trip.
   Open: exact snapshot serialization format and how the app orders a
   mixed-action queue (`bundle_mixed_action_queue_verify_all`) before applying
   any of its forms — all-or-nothing vs partial apply on step failure.
2. **One tool/form (existing Query), multi-stop via `find_sequence`.**
   Assumed: bundles map to `find_sequence`; the "gas and lunch and a restroom"
   contract stays 2 steps with `require_restroom` (restroom is not a third
   step) unless deliberately changed. Open: how a mixed-action sentence (stop +
   set_preference) is split into multiple forms in one turn without breaking
   "one form per turn", and which template summarises the queue.
3. **Clarifying questions are app templates.**
   Assumed placeholder slot/template ids: slots `detour_max`, `category`;
   templates `clarify_detour`, `clarify_category`, `clarify_limit`,
   `repeat_request`, `applied_stop`, `applied_alternative`, `options_summary`,
   `cancelled`, `preference_saved`, `skipped_passed_stop`,
   `out_of_coverage_expanded_pack`, `queue_verified_summary`,
   `fallback_rule_result`. Open: freeze exact ids/enums and whether a slot
   answer can also change another slot.
4. **Trigger stays `rule_first`.**
   Assumed: the model is called only when the rule parser returns `clarify`.
   Known gap exposed by the bed: `clarify_detour_roundtrip_applies` expects the
   loop to ask for a missing detour slot for "Somewhere to eat nearby.", but
   the current rule parser plans immediately. Open: whether the loop adds a
   pre-planner slot check, or this scenario stays aspirational until parser
   triggers broaden. `timeout_rule_first_fast_path` assumes the rule parser
   handles "Find a gas station." without a model call; "Remember max 8 minutes
   detour." falls through to the model.
5. **Context: delete conversation from model each turn; keep trip notebook.**
   Assumed: notebook holds prefs, stops, last-plan summary, one pending slot;
   clarify round-trips, cancels, and drive-past alternatives read/write it.
   Open: slot expiry when the user changes topic, and whether prefs updated in
   a mixed-action queue stay applied if a stop step later fails.
6. **No LLM summarisation of important facts.**
   Assumed: prefs/stops are copied exactly; runnable tests already check exact
   `prefs` and stop roles/names. Open: snapshot size caps when many pending
   stops/preferences exist (not yet exercised; could add a long-trip scenario
   once caps are defined).
7. **Retry once with error shown, then fallback; caps 3 clarifications, ~2 s.**
   Assumed: `retry_count=1`, `fallback_used`, `max_clarification_rounds=3`,
   `max_model_call_seconds=2.0`. Open: whether 2 s is per attempt or total
   including retry; whether a forbidden-field rejection consumes the one
   retry; what fallback says when the rule parser also returns `clarify`;
   whether a clarify cap resets per request or per trip.
8. **Voice specifics (Milestone C).**
   Assumed: each `say` step equals one push-to-talk utterance; textual bed is
   voice-agnostic. Open: mapping between template ids above and the TTS
   `VoiceFrontEnd` catalog, and how a second button press/cancel interrupts a
   pending clarify or retry (cancel scenario currently assumes a text
   "Never mind.").

## Non-goals / notes

- No parser, planner, `parser_llm`, `tool_schema`, `voice.py`, or other
  track's files were edited.
- The runner is offline only (fake router + in-memory stores + temporary tiny
  route pack); it does not need prepared corridor data or Valhalla.
- `test_voice_bench.py` failures observed in the shared tree come from another
  in-progress track, not from this test bed.
