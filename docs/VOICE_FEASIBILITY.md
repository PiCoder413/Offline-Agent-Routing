# Voice Feasibility — Milestone C measurement bed

Status: measured on WSL Ubuntu (desktop CPU, file-based audio, no microphone).
Scope: offline STT (Vosk small English) and offline TTS (Piper + one English
voice) accuracy, latency, and resource use for the Phase 2 Milestone C voice
stack. No conversation loop was implemented and `src/roadtrip/voice.py` was not
modified. Raw results and all per-clip rows live in
[`docs/results/voice_bench.json`](results/voice_bench.json) (gitignored), and
WAV artifacts live under `~/.cache/roadtrip/voice/wav/`.

## TL;DR

- **Both offline components work on WSL with no install blockers.** Vosk
  `vosk-model-small-en-us-0.15` + `vosk==0.3.45` decode Piper WAVs; Piper
  `2023.11.14-2` + `en_US-lessac-medium` synthesize all 50 clips.
- **WER on clean synthetic speech is 5.7%**, rising to **9.1% at 10 dB SNR**
  and **12.0% at 5 dB** (RMS-based synthetic road noise). Number phrases
  ("20 minutes", "5 minutes off the highway", "0.5") survive cleanly.
- **Task-level impact is bigger than WER suggests**: rule-parser `op` accuracy
  on transcripts drops from 98.0% on the original text to **88.0% clean /
  80.0% at 10 dB / 74.0% at 5 dB**; 8 / 14 / 16 of 50 transcripts change the
  parsed instruction versus the original text. Main culprits: `gas -> guess`,
  `stop -> stuff` under noise, dropped punctuation/dashes flipping negation,
  and `EV` / `mini-mart` compound-word splits.
- **Recommendation:** prefer **platform on-device STT** (Android/iOS system
  recognizer) as primary and keep Vosk small EN only as an offline fallback;
  prefer **platform TTS** as primary and keep Piper only as an offline
  fallback with a **permissively licensed voice** (the Lessac medium voice is
  trained on the research-only Blizzard 2013 Lessac corpus). Harden the rule
  parser for punctuation/negation before relying on raw Vosk output.

## Setup commands (reproducible)

The `.venv` is uv-managed (no `pip` inside) and WSL had no `unzip`; use
`uv pip` and `python3 -m zipfile`. Nothing is added to `pyproject.toml`.

```bash
# from repo root on WSL
uv pip install --python .venv/bin/python vosk        # installed vosk==0.3.45

mkdir -p ~/.cache/roadtrip/voice && cd ~/.cache/roadtrip/voice
curl -LO https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip
python3 -m zipfile -e vosk-model-small-en-us-0.15.zip .

curl -LO https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_linux_x86_64.tar.gz
tar -xzf piper_linux_x86_64.tar.gz

curl -LO https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx
curl -LO https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json
```

Quirks observed (no hard blockers):
- `pip` is not present in `.venv`; `uv pip install --python .venv/bin/python ...` worked.
- `unzip` is not installed in WSL; `python3 -m zipfile -e` extracted the model.
- The standalone Piper release binary expects `LD_LIBRARY_PATH` pointing at
  its extracted directory (`~/.cache/roadtrip/voice/piper`). The bench script
  sets this per call and uses `--output_file <path>` (one WAV per clip).
- `vosk` imports `requests`/`urllib3`/`tqdm` at module import; on a cold
  OneDrive-backed `/mnt/c` venv the first import can be slow
  (tens of seconds), but decoding itself is fully offline.
- Downloads/extracted files live outside Git (~195 MB total under
  `~/.cache/roadtrip/voice/`); the zip/tar archives were removed after
  extraction.

## Models downloaded

| Layer | Name / artifact | Size | License | Notes |
|---|---|---|---|---|
| STT model | `vosk-model-small-en-us-0.15` | 70.9 MB extracted (41.2 MB zip) | Apache-2.0 (Alpha Cephei) | Small mobile English Kaldi model; README cites 10.38 TED-LIUM / 9.85 LibriSpeech test-clean WER, 0.11xRT desktop. |
| STT binding | `vosk` PyPI package `0.3.45` | ~? (installed into `.venv`) | Apache-2.0 | Pulls `requests`, `urllib3`, `tqdm`, `srt`, `websockets`, `cffi`. |
| TTS runtime | Piper `2023.11.14-2` `piper_linux_x86_64` | 72.5 MB extracted (26.5 MB tar.gz) | Piper code MIT; bundled `espeak-ng` data/libs GPL-3.0 | Includes `piper` CLI, `espeak-ng-data`, `libonnxruntime.so`, `libpiper_phonemize.so`, `libtashkeel_model.ort`. |
| TTS voice | `en_US-lessac-medium` (`en_US-lessac-medium.onnx` + `.onnx.json`) | 63.2 MB | **Blizzard 2013 Lessac research licence** (model card links CSTR Blizzard licence; research/non-commercial — verify before distribution) | 22,050 Hz mono, 1 speaker, medium quality, espeak `en-us` phonemization. |

## Bench design

Script: [`scripts/09_voice_bench.py`](../scripts/09_voice_bench.py).
Run:

```bash
.venv/bin/python scripts/09_voice_bench.py --self-check
.venv/bin/python scripts/09_voice_bench.py --max-clips 50 --force-synth --snr 10 5 \
    --out docs/results/voice_bench.json
.venv/bin/python -m pytest tests/test_voice_bench.py -q
```

- **Utterances (50):** all 19 `data/scenarios.json` phrases plus 31
  `data/parser_breadth.json` phrases selected deterministically: all 8
  negation-tagged cases, then round-robin across `(op, category)` groups
  (fuel, food, vegetarian, cafe, charging, restroom/rest_area, convenience,
  water, parking, alternatives/deadlines, sequences, replace/remove/reorder,
  preference, clarify). Covers numbers like "20 minutes", "5 minutes off the
  highway", "30 minutes", "0.5 minutes". `data/*.json` is only read.
- **TTS:** each clip synthesized individually with Piper CLI to
  `~/.cache/roadtrip/voice/wav/<id>.wav` (22,050 Hz mono 16-bit). Cold CLI
  timings include process start + voice load. A separate warm batch runs one
  Piper process over 12 lines (`--output_dir`) to estimate amortized
  throughput.
- **Noise:** synthetic stationary road noise (deterministic Gaussian shaped
  with 1/sqrt(f) tilt and 1.2 kHz low-pass, ~-20 dBFS) mixed at **10 dB** and
  **5 dB** RMS SNR (measured SNR verified 10.00 / 5.00 dB). Noisy WAVs are
  resampled to 16 kHz and saved under `wav/noise_10db/` and `wav/noise_5db/`.
  This is *not* a real cabin recording; real human speech + road noise will be
  harder.
- **STT:** Vosk decodes the 16 kHz mono clips in 160 ms chunks via
  `KaldiRecognizer.AcceptWaveform` (streaming-style file decode), with one
  warm-up clip per condition excluded from stats. `decode_ms` is the
  time-to-final-transcript from first chunk fed to `FinalResult()`; `tail_ms`
  is last-chunk-to-final; `rtf = decode_ms / audio_ms`.
- **WER:** token-level Levenshtein after normalization (lowercase, punctuation
  stripped, apostrophes removed, bare integers/decimals converted to English
  words so `20` == `twenty` and `I-5` == "eye five"; hyphens split tokens).
  `corpus_wer` = total edits / total reference tokens; `mean_clip_wer` averages
  per-clip WER. Per-clip S/D/I counts are in the JSON.
- **Intent preservation:** each transcript is fed to the deterministic rule
  parser (`roadtrip.parser.parse`) and compared with the dataset's expected
  `op`, `category`, and checked fields; `intent_changed` compares the parsed
  `Query` fields on the transcript against parsing the original text.
- **Host caveat:** measured on a shared WSL desktop (12 logical CPUs, load
  average ~3.3–4.2 during the run from other processes). STT latency varied
  noticeably across conditions (clean decode p50 2.21 s vs 10 dB p50 1.08 s for
  the same audio lengths; standalone rechecks gave ~2.2 s for ~2.4 s audio,
  RTF ~0.8–0.9). Treat latency as a desktop-WSL upper bound with variance, not
  a phone number.

## Results

### STT accuracy and intent preservation (50 clips)

| Condition | Corpus WER | Mean clip WER | Perfect clips | Op acc | Category acc | Field acc | Intent changed vs original parse |
|---|---:|---:|---:|---:|---:|---:|---:|
| clean | 5.7% | 5.5% | 70% | 88.0% (44/50) | 91.9% (34/37) | 83.3% (10/12) | 8 |
| noise 10 dB | 9.1% | 9.1% | 50% | 80.0% (40/50) | 89.2% (33/37) | 75.0% (9/12) | 14 |
| noise 5 dB | 12.0% | 13.0% | 46% | 74.0% (37/50) | 91.9% (34/37) | 66.7% (8/12) | 16 |
| rule parser on original text (no STT), reference | — | — | — | 98.0% (49/50) | 100% (37/37) | 91.7% (11/12) | 0 |

The one category-total difference (37, not 50) is because only cases with an
expected category are scored. The baseline op miss is `b_seq_03` ("find coffee
and then a restroom" is expected `find_sequence`, the rule parser returns
`find_stop`), and the baseline field miss is one of the tagged
`llm_rescue`/`rule_silent_miss` breadth cases; these are parser-suite
expectations, not STT errors.

Clean edits: 21 substitutions, 1 deletion, 2 insertions. 10 dB: 31/3/4. 5 dB:
40/4/6.

### STT latency and resources

| Condition | Decode p50 | Decode p95 | Tail p50 / p95 | RTF p50 / p95 | Audio p50 |
|---|---:|---:|---:|---:|---:|
| clean | 2211 ms | 3310 ms | 75 / 161 ms | 0.818 / 1.234 | 2743 ms |
| noise 10 dB | 1084 ms | 1676 ms | 30 / 86 ms | 0.413 / 0.659 | 2743 ms |
| noise 5 dB | 1519 ms | 2611 ms | 46 / 158 ms | 0.479 / 1.233 | 2743 ms |

(Desktop WSL under shared host load; see caveat above. Decode is single-core:
`cpu_ms` ≈ `decode_ms` per clip.)

- Model load: **2607 ms** (0.77–3.6 s across runs on this host);
  load CPU 2753 ms.
- RSS: 47.4 MB before model -> **171.2 MB after model load** (+123.8 MB);
  peak RSS 213.6 MB after all 150 decodes; RSS 198.8 MB at end of run.
- Total process CPU over the full run (TTS driver + all 150 decodes): 284 s.
- Rule parser latency on transcripts: p50 0.16–0.25 ms, p95 < 0.5 ms (negligible).

### TTS latency and resources

- 50/50 clips synthesized, 0 errors.
- Cold CLI per clip (one process + voice load each time):
  **p50 2081 ms, p95 2987 ms** (mean 2173, min 1357, max 3753);
  RTF wall p50 **0.787**; audio duration p50 2743 ms (mean 2806).
  CPU time p50 7651 ms per clip — Piper's ONNX runtime is multithreaded
  (~5–6 cores of CPU per wall second).
- Warm batch (one Piper process, 12 lines): 13.18 s total =
  **1098 ms/utterance wall incl. model load**, audio 40.9 s total,
  RTF **0.322** wall; CPU 6.1 s/utterance across threads.
  (For short template replies, per-utterance synthesis is much smaller than
  these 2–4 s test sentences.)
- Child process peak RSS (Piper): **228 MB**.

### Failure examples

Clean STT errors (mean 5.5% WER) are already task-relevant:

| Utterance | Transcript (clean) | Effect |
|---|---|---|
| "I need to fill up, where's the nearest gas?" | "i need to fill up where's the nearest **guess**" | Fuel intent lost (rule parser still infers fuel from "fill up", so this one survives). |
| "We don't need a restroom, just gas." | "we don't need a restroom just **guess**" | Category lost; parser returns `clarify` instead of `find_stop/fuel`. |
| "We are not looking for parking, we need gas." | "we're not looking for parking we need **guess**" | Op drops to `clarify`, category `fuel` -> `None`. |
| "Find a gas station — no restroom needed." | "find a gas station **know** restroom needed" | Negation cue lost; `require_restroom` flips to `True`. |
| "We don't want coffee, find us lunch instead." | "we don't want coffee find us lunch instead" (WER 0) | Dropped comma alone flips parse from `find_stop/food` to `clarify` — rule parser punctuation sensitivity. |
| "It's getting dark, find a staffed rest area ahead." | "it's getting dark find a **staff to** rest area **head**" | "staffed" preference word lost; `rest_area` category preserved. |
| "Grab some snacks and drinks at a mini-mart." | "grab some snacks and drinks at a **minimum art**" | Compound word split (category still convenience via "snacks"). |
| "Find an EV charging station without backtracking." | "find **any be** charging station without backtracking" | "EV" split; category preserved via "charging". |
| "Find an EV fast charger in the next 30 minutes." | "find any v fast charger in the next thirty minutes" | Numbers fine (`thirty` matched to `30`). |
| "Find somewhere to eat within 0.5 minutes off the highway." | "find somewhere to eat **with and** zero point five minutes off the highway" | Number preserved as words; extra words from "within". |

At 10 dB / 5 dB noise new breakages appear:

- `stop -> stuff`: "Remove our next stop." -> "remove our next **stuff**"
  (both 10 and 5 dB), and "Remove our next stop." at 5 dB -> "the nouvelle
  were next stuff" (WER 1.00, `remove_stop` -> `clarify`).
- "Replace our next stop." -> "replace our next **stuff**" (`replace_stop` ->
  `clarify`); "Put the gas stop before the food stop." -> "put the gas stop
  before the food **stamp**" (`reorder_stops` -> `find_sequence`).
- "Reorder the stops so we eat first then get gas." -> "the ordered to stop so
  we eat first and get **guess**" (`reorder_stops` -> `find_stop`).
- "Let's eat first and get gas afterward." -> "...and to get **guess**
  afterward" (`find_sequence` -> `find_stop`).
- "Please stop every 90 minutes from now on." -> "the start every ninety
  minutes from **know**" (`set_preference` -> `clarify`).
- "Find somewhere to eat, no more than 5 minutes off the highway." at 10 dB ->
  "...somewhere **tweet** no more than five minutes off the highway" -> parser
  drops to `clarify`.

Pattern: single-word content substitutions (`gas`, `stop`, `coffee`) and
punctuation removal are the dominant intent-breaking failure modes;
multi-word command verbs (`remove`, `replace`, `reorder`) and hyphenated
minimum-detour bounds are next. Negation handling is sensitive to punctuation
even at 0% WER, which is a parser robustness gap rather than an STT-only issue.

## Recommendation for the Pixel / iPhone target

### STT: platform on-device recognizer primary, Vosk small EN fallback

- **Use the platform on-device recognizer** (Android `SpeechRecognizer` with
  offline language pack / iOS `SFSpeechRecognizer` requiring on-device
  recognition) as the primary path where available. It is free in storage,
  hardware-accelerated/NPU-friendly, maintained by the OS vendor, and handles
  real driver speech (accent, road noise) better than a 2019-era 50 MB Kaldi
  model. Ship with the rule parser safety gate and clarify fallback either way.
- **Keep Vosk `vosk-model-small-en-us-0.15` as the strictly-offline fallback**
  (e.g., devices/regions without a usable on-device platform recognizer, or a
  "fully offline" toggle). It works, is Apache-2.0, only ~71 MB on disk and
  ~124 MB extra RAM, and its clean WER on TTS audio (5.7%) is good — but note
  this test set is *synthetic speech*; human speech in a moving car will be
  harder, and noisy-intent accuracy fell to 74% op accuracy at 5 dB SNR with
  16/50 instructions changed. Latency on this WSL host was RTF 0.4–0.9
  (single core); a midrange phone will be comparable or slower, so budget
  ~1–3 s per utterance unless Vosk is fed incrementally while the user speaks.
- **Mitigations before wiring Milestone C:** harden the rule parser so
  punctuation/em-dash removal and minor substitutions (`gas`/`guess`,
  `stop`/`stuff`) don't flip negation or drop ops; ensure `clarify` triggers
  the existing tiny-LLM `rule_first` rescue path; add a "repeat that" prompt
  on low-confidence/empty transcripts. These are parser/loop tasks, not voice
  bench changes.

### TTS: platform system voice primary, Piper offline fallback with a different voice

- **Use platform TTS** (Android `TextToSpeech` / iOS `AVSpeechSynthesizer`)
  as the primary path: zero download, very low latency, no licensing
  constraints, good pronunciation of exit numbers/place names. Template
  replies from `format_spoken_response()` are short and deterministic, so
  platform TTS is the lowest-risk choice.
- **Piper as an optional offline fallback only**, and **do not ship the
  `en_US-lessac-medium` voice** without checking its Blizzard 2013 Lessac
  research-only licence (it prohibits commercial speech-product use). Pick a
  voice trained on a permissive dataset (or record/commission one) and keep
  Piper's MIT code; note the bundled espeak-ng is GPL-3.0. Also note the
  standalone CLI here has ~1–2 s cold-start per invocation (voice load) and
  ~0.3x RTF wall in warm batch on desktop; on a phone, keep a persistent
  process/native library rather than spawning the CLI per sentence. Peak RSS
  ~228 MB is acceptable only as a fallback.
- Resource budget: Vosk (~170 MB RSS) + Piper (~230 MB peak) + tiny LLM
  (~0.4–0.6 GB Q4) is ~0.8–1 GB; using platform STT/TTS removes ~400 MB and
  the voice-licence risk, leaving only the tiny LLM on device.

## Files changed

- `scripts/09_voice_bench.py` — new measurement bed (Piper synthesis, noise
  mixing, Vosk chunked decode, WER/latency/resources/intent metrics, JSON +
  summary table). Pure helpers are import-safe for tests.
- `tests/test_voice_bench.py` — 11 offline pure-helper tests (WER, edit
  distance, number normalization, noise mixing SNR, deterministic noise,
  resampling, WAV I/O, utterance selection, nullable field matching). No models
  or audio needed.
- `docs/VOICE_FEASIBILITY.md` — this report.
- `docs/results/voice_bench.json` — raw results (gitignored); WAVs/noisy WAVs
  under `~/.cache/roadtrip/voice/wav/`.
- Untouched: `src/roadtrip/voice.py`, `pyproject.toml`, `data/*`, other
  scripts/tests, `AGENTS.md`, `docs/EXPERIMENTS.md`, `docs/LOOP_ARCHITECTURE.md`.
