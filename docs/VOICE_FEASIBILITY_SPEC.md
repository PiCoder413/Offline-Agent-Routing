# Track C — voice feasibility bench (handoff spec)

Status: ready for a parallel chat. Read `AGENTS.md`, `docs/PHASE2_PLAN.md`
(Milestone C), `docs/LOOP_ARCHITECTURE.md` (draft), `src/roadtrip/voice.py`,
`src/roadtrip/parser_bench.py` / `data/parser_breadth.json` (text sources).

## Goal

De-risk Milestone C voice stack on WSL/desktop: measure offline STT (Vosk) and
offline TTS (Piper) accuracy, latency, and resource use. Do NOT implement the
conversation loop or change `src/roadtrip/voice.py`; this is a measurement
bed that produces numbers and a recommendation.

## Scope

1. Install into the existing `.venv` (allowed; do not edit `pyproject.toml`)
   and download models into `~/.cache/roadtrip/voice/` (outside Git):
   - Vosk small English model (~50 MB, e.g. `vosk-model-small-en-us-0.15`)
   - Piper binary/runtime + one English voice (~60 MB)
   If package installation is problematic on WSL, document exact blockers and
   fall back to whichever of STT/TTS works; report partial results honestly.
2. Build `scripts/09_voice_bench.py` (new) that:
   - Generates or reuses ~40–60 short utterances covering our parser suite
     phrases (fuel, food, cafe, restroom, negation, multi-intent, numbers like
     "20 minutes", "5 minutes off the highway") — read from
     `data/parser_breadth.json` / `data/parser_scenarios.json` (read-only).
   - Synthesizes speech with Piper to WAV (if TTS works), optionally mixes
     synthetic highway noise at 1–2 SNR levels (simple RMS-based noise).
   - Runs Vosk on the WAVs and reports WER per clip + p50/p95 time-to-final-
     transcript, with/without noise if generated.
   - Measures process RSS/CPU/timing for model load and per-utterance STT/TTS.
   - Optionally compares transcript -> rule parser (`roadtrip.parser.parse`)
     intent preservation (op/category match vs original text expectations) so
     we know whether STT errors change instructions.
   - Emits JSON to `docs/results/voice_bench.json` and prints a summary table.
3. Write `docs/VOICE_FEASIBILITY.md`: setup commands, downloaded model names/
   sizes/licenses, numbers, WER examples, failure modes (e.g. "gas" ->
   "guess", "restroom" -> "rest room"), recommendation on Vosk vs platform
   STT and Piper vs platform TTS for the Pixel/iPhone target.
4. Optional offline unit test `tests/test_voice_bench.py` that runs only pure
   helpers (e.g. WER computation, noise mixing math) without models/audio.

## Owned files (only these may be modified/created)

- `scripts/09_voice_bench.py` (new)
- `tests/test_voice_bench.py` (new, optional; pure helpers only)
- `docs/VOICE_FEASIBILITY.md` (new)
- `docs/results/voice_bench.json` + WAV artifacts under
  `~/.cache/roadtrip/voice/` (outside Git; gitignored `docs/results/`)

Do **not** touch: `src/roadtrip/voice.py`, `pyproject.toml`, `AGENTS.md`,
`docs/EXPERIMENTS.md`, `docs/LOOP_ARCHITECTURE.md`, `data/*`,
`scripts/06_*`, `scripts/07_*`, `scripts/08_*`, or any test file used by other
tracks. Do NOT run `git add`/`git commit`/`git push`; another chat is working
in the same tree.

## Environment notes

- WSL Ubuntu, `.venv` Python 3.12; run via
  `wsl bash -lc "cd /mnt/c/Users/bhara/OneDrive/Desktop/Offline-Agent-Routing && .venv/bin/python ..."`.
- There is no guaranteed microphone/audio device in WSL; use Piper-generated
  WAV and file-based Vosk decoding (no live mic required).
- Keep downloads outside the repo; total under a few hundred MB.
- Existing 229 tests must still pass if you add tests.
