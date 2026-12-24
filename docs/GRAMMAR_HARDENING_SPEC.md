# Track B — grammar and parser-contract hardening (handoff spec)

Status: ready for a parallel chat. Read `AGENTS.md`, `docs/EXPERIMENTS.md` §8
(including 8d, the Qwen2.5-1.5B probe), `docs/PHASE2_PLAN.md`,
`src/roadtrip/tool_schema.py`, `src/roadtrip/parser_llm.py`,
`src/roadtrip/parser_bench.py`, `src/roadtrip/models.py`.

## Goal

Reduce the parser-contract failure modes exposed by the 1.5B probe without
changing the deterministic safety architecture:

1. **Null / omitted numeric slots.** The 1.5B model fills unmentioned numeric
   fields with `0` (`lookahead_min: 0`, `stop_duration_min: 0`,
   `default_max_detour_min: 0`) and the validator correctly rejects them
   (`out_of_range` / `invalid_preference_value`), which caused ~22 of 28
   schema failures in `llm_only`. Update the GBNF grammar
   (`tool_schema.query_gbnf()`) so optional numeric/boolean fields may be
   emitted as `null` or omitted, and update `validate_query_payload()` so an
   explicit `null` is treated as absent (never as 0). Keep the fixed-order,
   single-occurrence, capped-array, bounded-`ws` grammar structure.
2. **Op-specific grammar subsets.** `steps` should only be permitted for
   `find_sequence` (and rejected as non-empty for other ops), `precedences`
   only where meaningful (`reorder_stops` / `find_sequence`), `preferences`
   only for `set_preference` (verify against existing tests/planner
   expectations before tightening; don't break existing valid queries).
   Keep one top-level grammar if the runner cannot load different grammars per
   op, or expose helper(s) `query_gbnf(op=...)` with default unchanged.
3. **Prompt/few-shot improvements.** Add a few compact worked examples to the
   system prompt builder for the failure modes (negation, "top off",
   "remember max 8 min detour", "skip next stop") without bloating the prompt;
   keep `no_think` user-turn marker behavior.
4. **Category scoring (opt-in only).** Add a helper
   `normalize_category_for_scoring()` (e.g. `restaurant`/`fast_food`/`cafe`
   counted as `food` only when expected `food`) usable by callers, but do NOT
   change the default metric definitions in `evaluate_parser`; any new option
   must be opt-in and documented. Do not edit the dataset files.

## Owned files (only these may be modified/created)

- `src/roadtrip/tool_schema.py`
- `src/roadtrip/parser_llm.py`
- `src/roadtrip/parser_bench.py`
- `tests/test_phase2_voice_llm.py`
- `tests/test_parser_suites.py`
- `docs/GRAMMAR_HARDENING_NOTES.md` (new)
- Optional benchmark reports with unique names:
  `docs/results/parser_bench_qwen25_1.5b_*_hardened.json` (gitignored)

Do **not** touch: `data/parser_suite_*` (another chat owns them),
`scripts/06_parser_bench.py` (dataset chat owns it), `src/roadtrip/parser.py`
(rule parser — do not edit), `src/roadtrip/planner.py`,
`docs/EXPERIMENTS.md`, `AGENTS.md`, `README.md`, `docs/LOOP_ARCHITECTURE.md`,
`scripts/07_*`, `scripts/08_*`, `data/model_manifest.json`.

## Constraints

- Keep all existing 229 tests passing; add tests for new grammar/validator
  behavior in your owned test files.
- Backward compatibility: existing `Query` JSON payloads and tests must still
  work; `query_gbnf()` remains accepted by `llama-server`.
- You may start the already-installed `llama-server` on a free port (e.g.
  8091; 8080 is used) with `scripts/08_llama_server.sh`,
  using existing GGUFs in `~/.cache/roadtrip/models/` (0.5B, 0.6B, 1.5B).
  Stop the server when done. Do NOT download new models.
- Run benchmarks using the existing CLI (`--suite all`, modes, `--sim-check`);
  save reports under `docs/results/` with `_hardened` suffix. Do not modify
  the script.
- Do NOT run `git add`/`git commit`/`git push`; leave changes uncommitted for
  review. Other chats are editing other files in the same working tree.
- Use WSL for Python/tests:
  `wsl bash -lc "cd /mnt/c/Users/bhara/OneDrive/Desktop/Offline-Agent-Routing && .venv/bin/python -m pytest"`.

## Deliverables / notes file

`docs/GRAMMAR_HARDENING_NOTES.md`: what changed, grammar diff summary, before
vs after benchmark numbers for rule baseline + Qwen2.5-1.5B (llm_only GBNF,
llm_first, rule_first with `--sim-check`), remaining failure modes, and any
contract decisions that need main-chat review.
