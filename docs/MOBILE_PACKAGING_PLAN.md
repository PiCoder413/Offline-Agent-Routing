# Mobile Packaging Plan — Android / Pixel spike for the offline road-trip stack

Status: **plan + unbuilt skeleton** (audited 2026-12-23). Nothing in this
document has been compiled or run on an Android device. The build machine has
JDK 21 but no Android SDK/NDK, Gradle, adb, or emulator (see §2), so this
delivers the architecture, the planned `android/` project skeleton, and the
exact commands needed to get a runnable APK on the Pixel.

Goal: de-risk a ~2-week Pixel test of the offline stack —
llama.cpp + tiny GGUF parser, Vosk STT, platform `TextToSpeech`, bundled route
pack + POI SQLite, **zero network** — while the deterministic Python planner
remains the reference safety gate. No model, route, or ETA logic moves into the
LLM.

## 1. Scope: what the spike tests and what it does not

**In scope (must work in airplane mode on a Pixel):**

1. llama.cpp runs a 0.5B-class GGUF (and optionally Qwen3-0.6B) in-process via
   JNI, with the existing compact GBNF grammar passed to the sampler.
2. Vosk `vosk-model-small-en-us-0.15` decodes push-to-talk audio offline
   (and the app can prefer the platform on-device recognizer where available).
3. Platform `TextToSpeech` speaks deterministic templated replies using a
   non-network voice.
4. The route pack (`routepack_i5.sqlite`) and base POI store (`pois.sqlite`)
   are bundled and open read-only from app-private storage.
5. No network permission is declared; all measurements run in airplane mode.
6. Real-device numbers: RAM/PSS, model load, TTFT, time-to-reply, STT/TTS
   latency, battery/thermal drift, fallback behavior.

**Out of scope for this spike (owned by Track F / later milestones):**

- Porting the full deterministic planner/verifier and rule parser to the app.
  The spike ships a clearly labelled **simulated** `StubPlanner` behind a
  versioned `PlannerBridge` interface (§5). Every reply produced by the stub is
  marked `simulated=true` in logs and shown as `[SIMULATED PLAN]` on screen.
- On-device Valhalla routing. The spike reads the pack SQLite (including
  `places.along_km` / `offset_km`) and uses the interface boundary; routing
  parity is a Track F item (§4.3).
- Piper TTS, wake word, live traffic, menus/reviews fetching, iOS.

## 2. Environment audit (as found, 2026-12-23)

| Component | Windows host | WSL (Ubuntu, WSL2) | Notes |
|---|---|---|---|
| JDK | **JDK 21.0.6** (Eclipse Adoptium, `C:\Program Files\Eclipse Adoptium\jdk-21.0.6.7-hotspot`), `javac 21.0.6` works | not installed | `JAVA_HOME` is **not set** on Windows |
| Gradle | not installed (`gradle` not on PATH, no `~/.gradle`) | not installed | Gradle wrapper jar not present in repo |
| Android SDK / NDK | not found under `%LOCALAPPDATA%\Android\Sdk`, `C:\Android`, or `C:\Program Files\Android`; `ANDROID_HOME`/`ANDROID_SDK_ROOT` unset; no `sdkmanager`, no `ndk-build` | not found (`~/Android/Sdk`, `/opt/android-sdk`, `/usr/lib/android-sdk`) | **blocker for building an APK** |
| adb / emulator | not on PATH; no platform-tools found | not installed | **blocker for deploying/measuring on Pixel** |
| Android Studio | not installed | n/a | not required if command-line tools are used |
| C/C++ toolchain | n/a | `gcc`/`g++` present; `cmake`/`ninja` **not** installed | NDK ships its own CMake/Ninja |
| Python | n/a | `.venv` Python 3.12.13 works | `docs/results/`, `data/prepared/` present |
| llama.cpp host runtime | — | `~/.cache/roadtrip/bin/llama-server` (b13665 Linux x64 build) present | Linux binary, not usable on Android |
| GGUF models (cache) | — | Qwen2.5-0.5B Q4_K_M 491,400,032 B; Qwen3-0.6B Q4_K_M 396,705,472 B; Qwen2.5-1.5B Q4_K_M 1,117,320,736 B | outside Git, not downloaded again |
| Route pack | — | `data/prepared/routepack_i5.sqlite` 1,490,944 B; schema 1; 831 places, 104 exits, 831 R*Tree rows, 322.163 km / 10,312.7 s | read-only asset candidate |
| Base POI store | — | `data/prepared/pois.sqlite` 462,848 B | optional asset |
| Pixel / device | not connected | — | no hardware measurements performed |

**Checked metadata only (not downloaded):** the llama.cpp release `b13665`
(already used on the host) publishes `llama-b13665-bin-android-arm64.tar.gz`
(89.0 MB) and `llama-b13665-bin-android-arm64-snapdragon.tar.gz` (76.7 MB).
These are prebuilt Android CLI binaries/shared libraries, useful for a
pre-JNI on-device latency probe via `adb shell`, not a JNI wrapper.

**Vosk Android dependency:** Maven Central lists
`com.alphacephei:vosk-android` (0.3.47, 0.3.70, 0.3.75; latest 0.3.75 published
2025-12-08, Apache-2.0, pulls JNA aar). The skeleton pins 0.3.75; fall back to
0.3.47 if the newer AAR causes issues.

**What was actually run for this deliverable:** environment probes, a read-only
SQLite inspection of `routepack_i5.sqlite`, and the llama.cpp GitHub release
metadata lookup. **No Gradle build, no APK, no emulator, no Pixel run.**

## 3. Android architecture (spike)

Single-module, single-Activity Kotlin app with **no AndroidX dependency** (plain
framework `Activity` + programmatic Views) to keep the first build small and
reduce build failure modes. Package: `com.roadtrip.spike`. `minSdk 26`,
`targetSdk 35`, `arm64-v8a` only.

```
 ┌──────────────────────────── Android app process (offline, no INTERNET) ─────────────────────────────┐
 │                                                                                                     │
 │  Push-to-talk (AudioRecord 16 kHz mono PCM)                                                         │
 │      │                                                                                              │
 │      ├─ primary (later): platform on-device SpeechRecognizer (API 31+ createOnDeviceSpeechRecognizer)│
 │      └─ fallback (spike): Vosk Android AAR + assets/model-en-us -> filesDir/model                   │
 │                 │ transcript + timing                                                               │
 │                 ▼                                                                                   │
 │  VoiceLoopController (app owns the loop; one model call per turn)                                   │
 │      ├─ 1. RuleFirstParser (Track F / Kotlin port) ── hit ───────────────┐                          │
 │      ├─ 2. miss/clarify -> SnapshotBuilder (TripNotebook, no chat log)    │                          │
 │      │        -> LlamaBridge.generate(prompt, gbnf, maxTokens=80, timeoutMs=2000)                   │
 │      │             └─ JNI: libroadtrip_llama_jni.so -> libllama (llama.cpp pinned b13665)           │
 │      │        -> FormValidator (whitelist/bounds from tool_schema.py; forbidden fields rejected)     │
 │      │        -> retry once with validator error; still bad -> rule parser fallback                 │
 │      ├─ 3. PlannerBridge.execute(PlanRequest JSON) -> PlanResult JSON   │                          │
 │      │        (spike: StubPlanner, simulated=true; Track F: real deterministic planner+verifier)    │
 │      ├─ 4. SpokenReplyTemplate.format(PlanResult) (deterministic template, never model words)        │
 │      └─ 5. TtsSpeaker -> platform TextToSpeech (US English, non-network voice)                      │
 │                                                                                                     │
 │  Read-only assets copied once to filesDir: routepack_i5.sqlite, pois.sqlite (optional),              │
 │  model-en-us/ (Vosk), query.gbnf; GGUF from external files dir (debug push) or assets (bundled).     │
 │  MetricsLogger -> filesDir/metrics/events.jsonl (local JSONL, exported via adb pull).               │
 └─────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

Threading rules: audio capture and Vosk on a worker thread; llama load and
inference on a **single** dedicated inference executor (never the main thread);
`TextToSpeech` on the main thread; UI updates posted to main. A per-turn timeout
cancels sampling by checking elapsed time between decoded tokens and stops
generation; a timed-out turn is treated as a failed form.

### 3.1 llama.cpp integration

- **Primary path: JNI via NDK/CMake**, following the pattern of llama.cpp's
  official `examples/llama.android` module: the app's `CMakeLists.txt` adds the
  pinned llama.cpp checkout (`-PllamaCppDir=<path>`) and builds a small
  `roadtrip_llama_jni` shared library that links `llama` and exposes:
  - `nativeInit(modelPath, nThreads, ctxSize, gbnfGrammarOrEmpty) -> Long handle`
  - `nativeGenerate(handle, prompt, maxTokens) -> String`
  - `nativeFree(handle)`
  - `nativeTokenCount(handle, text) -> Int` (for prompt-size logging)
- **Grammar is applied in the sampler**: `llama_sampler_chain_add(chain,
  llama_sampler_init_grammar(vocab, grammar, "root"))` plus greedy sampling
  (temperature 0) so output is deterministic and cannot leave the Query shape.
  The GBNF asset must be exported verbatim from
  `roadtrip.tool_schema.query_gbnf()`; the spike runs without grammar if the
  asset is absent and logs `grammar_enabled=false`.
- **Prompt**: built in Kotlin (Qwen2.5 chat template; Qwen3 gets `/no_think` in
  both system prompt and user turn, matching `parser_llm.py`). `max_tokens=80`,
  `ctx=1024` (test 512 as a memory/time variant), threads = 4 big cores,
  `n_parallel=1`.
- **Model loading**: file path from app-private files dir (copied once from
  assets) or app-specific external files dir (debug `adb push`). Use
  `llama_model_load_from_file` + `llama_init_from_model` (API as of b13665).
  The JNI shim in the skeleton is written against that API and **not yet
  compiled**; minor signature drift at build time is expected.
- **Fallback probe without JNI**: push the prebuilt
  `llama-b13665-bin-android-arm64.tar.gz` contents + GGUF to `/data/local/tmp`
  on the Pixel via adb, run `llama-cli`/`llama-bench` in `adb shell` to get
  model-load/TTFT/tok-s before the app builds. This measures the SoC and model,
  not the app integration.
- **Not in the hot path**: Qwen3 thinking mode (disabled), 1.5B model (too
  large: ~1.87 GB RSS on desktop; capacity probe only), any LLM-generated
  spoken text, LLM access to routes/ETAs/detours.

### 3.2 Vosk STT

- Dependency: `com.alphacephei:vosk-android:0.3.75` (Maven Central; JNA comes
  transitively). Apache-2.0.
- Model: `vosk-model-small-en-us-0.15` (~70.9 MB extracted, 41.2 MB zip).
  Unpack the zip into `app/src/main/assets/model-en-us/` (directory contents,
  including its `uuid` file). At first launch the app copies/unpacks it into
  `filesDir/model` (`StorageService.unpack(context, "model-en-us", "model", …)`
  or a plain directory copy). Assets are read-only inside the APK; Vosk needs a
  real directory path.
- Audio: 16 kHz mono 16-bit PCM, `MediaRecorder.AudioSource.VOICE_RECOGNITION`,
  push-to-talk (press to start, release to get final result; partials shown in
  the UI). Requires runtime `RECORD_AUDIO` permission (only permission besides
  none).
- Fallback/preference: platform on-device `SpeechRecognizer` is preferred when
  available (no model download, vendor acoustic model); Vosk remains the
  guaranteed-offline path. The spike measures Vosk first because it is fully
  deterministic and needs no Google app or language pack.

### 3.3 TTS

- Android `TextToSpeech` (system service), `Locale.US`.
- On init, pick a voice with `!voice.isNetworkConnectionRequired` and, when
  available, highest quality among `en-US` voices; log the chosen voice name
  and record whether it is network-required. If no offline voice is installed,
  the UI states so and instructs the user to install offline voice data once
  while online (Settings → Text-to-speech → voice data), rather than silently
  falling back to a network voice.
- Replies are short deterministic templates (port of
  `format_spoken_response()`); latency is measured from `speak()` to
  `UtteranceProgressListener.onStart`.

### 3.4 Asset layout, storage, and permissions

| Asset (in `app/src/main/assets/`) | Source | Size | Packaging | Runtime location |
|---|---|---|---:|---|---|
| `routepack_i5.sqlite` | `data/prepared/routepack_i5.sqlite` | 1.49 MB | `noCompress "sqlite"` | copied to `filesDir/routepack_i5.sqlite`, opened `SQLITE_OPEN_READONLY` |
| `pois.sqlite` (optional) | `data/prepared/pois.sqlite` | 0.46 MB | `noCompress "sqlite"` | copied to `filesDir/pois.sqlite` |
| `model-en-us/**` | Vosk small EN zip | ~71 MB | standard asset tree | unpacked to `filesDir/model/` on first launch |
| `query.gbnf` | exported from `roadtrip.tool_schema.query_gbnf()` | < 5 KB | text | read into memory |
| `models/qwen2.5-0.5b-instruct-q4_k_m.gguf` (bundled) | `~/.cache/roadtrip/models/` | 491 MB | `noCompress "gguf"` | copied to `filesDir/models/` on first launch, or **not bundled** in debug and pushed with `adb push` to `getExternalFilesDir("models")` |
| `models/Qwen3-0.6B-Q4_K_M.gguf` (optional compare) | `~/.cache/roadtrip/models/` | 397 MB | `noCompress "gguf"` | same |

- Gradle `androidResources { noCompress += listOf("gguf", "sqlite") }` is
  required; compressed assets cannot be memory-mapped and copying a compressed
  0.5 GB asset is slow. For the 2-week spike, **debug builds read models from
  `getExternalFilesDir("models")`** (`/sdcard/Android/data/com.roadtrip.spike/files/models/`)
  so swapping a GGUF needs no rebuild and the APK stays ~80 MB. Bundling in
  assets is the release path.
- The route pack is copied once atomically (`.tmp` then rename) with a size
  check; subsequent launches open the existing copy. `RoutePackStore`-equivalent
  SQL is read-only. The pack has only 831 places, so if Android's SQLite lacks
  the R*Tree module the fallback is a plain `places` bbox scan (same columns),
  not a blocker — verify `SELECT count(*) FROM places_rtree` on device and log
  the result.
- Permissions: only `android.permission.RECORD_AUDIO` (+ runtime request).
  **No `INTERNET`, no external-storage permission, no cleartext traffic**
  (`usesCleartextTraffic="false"`, `allowBackup="false"`). Files live in
  app-private internal storage or app-specific external files dir (no
  `MANAGE_EXTERNAL_STORAGE`). Note Android app-bundle size limits only matter
  if publishing; this spike is a sideloaded debug APK.

### 3.5 Offline-only guarantees

1. The manifest declares no `INTERNET` permission, so the process cannot open
   sockets (including loopback HTTP to `llama-server` — the app uses in-process
   JNI, not a local server).
2. Build-time network is needed once to fetch Gradle/Kotlin/Vosk/llama.cpp
   sources; after that `--offline` builds work from the Gradle cache.
   Runtime needs none.
3. Airplane-mode verification is part of the test protocol (§6): Wi-Fi, mobile
   data, Bluetooth off; every feature must still work; `adb shell dumpsys
   package com.roadtrip.spike | grep -i permission` must show only
   `RECORD_AUDIO`.
4. TTS verifies the selected voice is not network-required; Vosk model is
   local; model/route assets are local; metrics are written locally and
   exported by adb.

## 4. Planner boundary (Track F integration)

### 4.1 Contract

The app never imports Python. The loop talks to the deterministic core through
one JSON contract and one Kotlin interface:

```kotlin
interface PlannerBridge {
    fun execute(requestJson: String): String  // PlanRequest -> PlanResult JSON
}
```

`PlanRequest` (versioned, `schema_version: 1`): trip notebook fields the
planner already uses — `origin`, `destination`, `depart_min`,
`stops` (id/name/lat/lon/kind/role), `prefs` (e.g. `default_max_detour_min`,
`stop_every_min`, `require_vegetarian`, `prefer_vegetarian`), and the validated
`query` object matching `tool_schema.py` (the same whitelist the LLM fills).
`PlanResult`: `ok`, `op`, `message`, `infeasible_reason`, `notes`,
`itinerary_before/after`, `selected`, `timings_ms`. The planner recomputes
routes/ETAs/detours itself; the LLM and the loop never supply them.

Loop rules (mirroring `docs/LOOP_ARCHITECTURE.md`): one model form per turn;
max 2 model attempts (1 retry with the validator error shown); ~2 s per-call
budget; 3 clarification rounds per request; spoken text always from templates
keyed on the real `PlanResult`; hard constraints (`require_vegetarian`,
`out_of_coverage`, deadlines) enforced only by the planner.

### 4.2 Implementation options for the deterministic core

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| **Kotlin port of the deterministic core** (`parser` rule path, `geo`, `hours`, `planner`, `routepack` read store, `simulator` invariants) | No Python runtime, single native inference thread, low memory, predictable startup | Must match Python exactly; needs golden-vector CI | **Recommended target for Track F** |
| Embedded Python (Chaquopy / python-for-android) | Reuses `src/roadtrip` unchanged | Licensing (Chaquopy is commercial), APK size, startup, GIL/threading with JNI, SQLite/Valhalla wheels on arm64 | Rejected for the spike |
| Native Valhalla on Android (`libvalhalla` + JNI) | Exact same routing/matrix as host | Heavy NDK build, large tiles/CPU, matrix quirks already seen | Not needed if corridor router passes parity (§4.3) |

**During the spike** the skeleton ships `StubPlanner`, which echoes the
validated Query and returns a canned `PlanResult` with `"simulated": true` and
a spoken template prefixed `Simulated plan:`. It exists only so STT/LLM/TTS/asset
measurements are not blocked on Track F; it is never presented as a real plan.

### 4.3 Offline routing in the Kotlin port

The pack already stores `polyline_points` in `pack_meta` and `along_km` /
`offset_km` for every place, plus `exits`. A `CorridorRouter` can compute
along-route distance between points (delta `along_km`) plus lateral offset
(`offset_km`, with a circuity factor) instead of running Valhalla. Plan:

1. Port the router interface (`route`, `matrix`, `locate`, `snap`).
2. Corridor implementation using polyline projection (`Polyline.project`) and
   the pack's `distance_km`/`time_s` average speed, with `offset_km` applied
   for eligible POIs and a small fixed penalty per off-ramp.
3. **Parity gate before Track F ships:** generate golden vectors on the host
   from `ValhallaRouter` for all 19 `data/scenarios.json` cases and the 40
   `data/loop_scenarios.json` cases (routes, matrices, detours, `ok`,
   `infeasible_reason`, selected POI). Accept only if every hard-gate outcome
   matches and detour error stays within a documented bound (proposal:
   ≤ 1.0 min or ≤ 15%, whichever is larger, with the max-detour bound widened
   by the measured error if needed). Out-of-coverage checks stay exact through
   the pack polyline `buffer_km + tolerance_km`.
4. If parity fails, the fallback is precomputed exit-to-exit travel-time
   matrices bundled in the pack (104 exits → small table) or native Valhalla.

## 5. Measurement plan for the Pixel

Baseline to record once per device/session: Pixel model, Android build
fingerprint, SoC, total RAM, screen brightness (fixed ~50%), airplane mode ON,
battery level and temperature, cold-start time. All timings are logged by the
app to `filesDir/metrics/events.jsonl` (monotonic clock, `elapsedRealtimeNanos`
/ `System.nanoTime`) and cross-checked with `logcat -v monotonic` timestamps.
Export: `adb pull /sdcard/Android/data/com.roadtrip.spike/files/metrics/events.jsonl`.
(Internal `filesDir` is not adb-pullable on user builds; the metrics logger
mirrors the file to `getExternalFilesDir("metrics")` for debug builds only.)

| Area | Metric | How measured | Spike target / pass gate |
|---|---|---|---|
| **RAM** | Cold process PSS; PSS after GGUF load; PSS after Vosk model load; peak during decode | `adb shell dumpsys meminfo com.roadtrip.spike` at each state; app logs `Debug.getPss()` before/after; `/proc/self/status` VmHWM | 0.5B Q4: model+process ≤ 1.2 GB PSS; Vosk added ≤ 250 MB; no OOM on a 6–8 GB Pixel |
| **Model load** | ms from `nativeInit` start to handle ready (cold file cache after reboot, warm relaunch) | app log; pair with `llama-bench` via prebuilt CLI if JNI not ready | Cold ≤ 4 s, warm ≤ 1.5 s for 0.5B Q4 (record, don't hard-fail yet) |
| **TTFT** | ms from prompt-ready to first token | JNI timestamps (`clock_gettime` before `llama_decode` and after first sampled token) + app wall time | p50 ≤ 800 ms, p95 ≤ 1.5 s on 0.5B for ~250-token prompt / ctx 1024 |
| **Time-to-reply** | STT-final → reply-ready (rule hit: parse+plan only; LLM hit: prompt+TTFT+decode+validate+plan) | app per-turn stage log over 30 warm-up + 50 measured utterances from `data/scenarios.json` + breadth sample; include rule-hit vs LLM-invoked split | LLM-invoked p95 ≤ 2.0 s; end-to-end p95 ≤ 4.0 s; 0 timeouts > 2 s unhandled (each must retry once then fallback) |
| **Decode speed** | tok/s, output tokens p50/p95 | JNI token count / decode time | ≥ 15 tok/s on 0.5B Q4 (4 threads); output p95 ≤ 80 tokens |
| **STT latency** | Vosk load ms; final-transcript ms from speech end; RTF; partial latency; WER on 20 known clips (clean + road-noise playback) | app logs; compare against `docs/VOICE_FEASIBILITY.md` baseline (WER 5.7% clean synthetic on host) | Vosk load ≤ 2 s; final latency ≤ 1.5 s for ≤ 4 s utterance; if worse, platform on-device recognizer becomes primary |
| **TTS latency** | `speak()` → `onStart` ms; total utterance duration; offline-voice flag | `UtteranceProgressListener` timestamps in app log | First audio ≤ 300 ms warm; selected voice `isNetworkConnectionRequired == false` |
| **Battery** | Battery %/mAh and CPU time across a scripted 15-min session (30 turns: 15 rule-hit, 15 LLM-invoked), vs 15-min idle baseline; screen on throughout | `adb shell dumpsys battery` before/after; `dumpsys batterystats --reset` before session; app CPU via `dumpsys cpuinfo` | LLM session drain ≤ 8 percentage points/15 min on a ~5000 mAh battery (record actual; flag if > 10) |
| **Thermal** | Max skin/SoC temperature and throttling over 20 consecutive LLM turns / 10 min | `adb shell dumpsys thermalservice` sampled every 30 s + app per-turn latency trend | No `THROTTLING_SEVERE`; p95 time-to-reply after 10 min ≤ 1.5× cold p95 |
| **Offline** | All features work with airplane mode ON and Wi-Fi/Bluetooth off; manifest has no INTERNET; TTS voice local; no DNS/socket attempts | manual checklist + `dumpsys package` permissions + `adb logcat` grep for network exceptions | 100% pass; any network dependency is a hard fail |
| **Stability/fallback** | 100 turns (mix rule/LLM, 10 malformed/adversarial, 5 forced timeouts, 5 empty transcripts) | app log; simulator/loop expectations once Track F lands; during spike: zero crashes, zero 2 s hangs, every failure followed by retry+fallback | 0 crashes; 0 stuck turns; 0 forbidden fields accepted (validator gate) |

Test script on device (after install): clear metrics, reboot for cold load,
measure cold model load; then run the in-app "LLM benchmark" (canned prompts,
logs per-turn stages); then push-to-talk 20 known sentences (same list as
`docs/VOICE_FEASIBILITY.md` originals) in quiet and with simulated road noise;
then 15-min battery/thermal scripted run; finally repeat with the 0.5B model
replaced by Qwen3-0.6B (and FunctionGemma 270M if the HF licence is accepted)
and with the LLM toggled off (rule-first only).

## 6. Fallback plan

Decision order if measurements miss targets:

1. **LLM too slow / hot / memory-heavy on Pixel:** first drop ctx to 512, batch
   128, 4 threads, no chat history (already), and test **Qwen2.5-0.5B Q4_K_M**
   (current default). If TTFT p95 > 1.5 s or time-to-reply p95 > 2.0 s or PSS
   > 1.2 GB, try **FunctionGemma 270M Q4** once the HF licence is accepted
   (~300 MB); if still short or gated, ship **rule-first only** (LLM disabled
   toggle, model absent from APK) — the deterministic planner and rule parser
   already handle the 19 regression scenarios (rule baseline op ~92%).
2. **STT weak/noisy or slow:** switch primary to platform on-device
   `SpeechRecognizer`; keep Vosk as a user-selectable "fully offline" fallback.
   If the Vosk model (`~71 MB` asset) is too heavy for an MVP APK, ship the
   platform recognizer first and add Vosk after.
3. **TTS latency or missing offline voice:** platform TTS remains primary; if
   no offline voice is installed, the app blocks the voice path and shows a
   setup instruction (no network TTS fallback). Piper is deferred because of
   the Lessac voice licence documented in `docs/VOICE_FEASIBILITY.md`.
4. **SQLite R*Tree missing:** fall back to bbox scan over 831 places (no
   functional change expected).
5. **Corridor router parity fails (§4.3):** precompute exit-level travel-time
   matrices in the pack, or add native Valhalla; do not ship a planner that
   changes hard-gate outcomes.
6. **Asset size / APK build friction:** keep the GGUF out of the APK for the
   spike (debug reads external files dir via adb push); bundle only the 1.5 MB
   route pack, 0.46 MB POI store, and Vosk model.

## 7. Exact remaining steps to get a runnable APK on the Pixel

None of these were executed here (no SDK/NDK/Gradle/adb on this machine).
Estimated downloads: Android command-line tools (~150 MB), SDK platform +
build-tools (~150 MB), NDK (~700 MB–1 GB), Gradle distribution (~130 MB),
llama.cpp source (~100 MB with git). Models are already cached on the host.

1. **Install Android command-line tools + platform-tools** on Windows (or WSL;
   Windows is simpler for USB adb):
   - Download the command-line tools zip from
     `https://developer.android.com/studio#command-line-tools-only`, extract
     to e.g. `C:\Android\cmdline-tools\latest`.
   - Set `JAVA_HOME=C:\Program Files\Eclipse Adoptium\jdk-21.0.6.7-hotspot`
     and `ANDROID_HOME=C:\Android\Sdk` (PowerShell profile or session).
2. **Install SDK packages + accept licenses:**
   ```powershell
   C:\Android\cmdline-tools\latest\bin\sdkmanager.bat --licenses
   C:\Android\cmdline-tools\latest\bin\sdkmanager.bat "platform-tools" "platforms;android-35" "build-tools;35.0.0" "ndk;27.0.12077973" "cmake;3.22.1"
   ```
   (Adjust versions if the skeleton's `compileSdk`/`ndkVersion` are bumped;
   Gradle 8.9 / AGP 8.7.3 / Kotlin 2.0.21 are pinned in the skeleton and work
   with JDK 21.)
3. **Get Gradle and the wrapper.** Either install Gradle 8.9 (e.g. from
   `https://gradle.org/releases/`) or open `android/` in Android Studio once
   (it generates `local.properties` and can sync). From `android/`:
   ```powershell
   gradle wrapper --gradle-version 8.9
   ```
   then use `.\gradlew.bat` for all builds. Create `android/local.properties`
   with `sdk.dir=C\:\\Android\\Sdk`.
4. **Fetch pinned llama.cpp source** (outside Git is fine):
   ```powershell
   git clone --recursive --depth 1 --branch b13665 https://github.com/ggml-org/llama.cpp C:\src\llama.cpp
   ```
5. **Export the grammar + stage assets** without hand-copying binaries:
   ```powershell
   # from repo root, WSL: copies routepack + pois, exports query.gbnf, unzips Vosk
   wsl bash -lc "cd /mnt/c/Users/bhara/OneDrive/Desktop/Offline-Agent-Routing && .venv/bin/python android/tools/prepare_assets.py --vosk-zip /path/to/vosk-model-small-en-us-0.15.zip"
   ```
   (This helper was dry-run on the host without the Vosk zip: routepack, pois, and
   the 3,920-byte `query.gbnf` staged successfully.)
   (Download the Vosk small EN zip from
   `https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip` if it
   is not already under `~/.cache/roadtrip/voice/`.) For the debug spike, do
   **not** put the 0.5 GB GGUF in assets; push it to the device later.
6. **Build the debug APK** (needs internet the first time for Gradle/Kotlin/
   Vosk dependencies; afterwards `--offline` works):
   ```powershell
   cd android
   .\gradlew.bat -PllamaCppDir=C:\src\llama.cpp assembleDebug
   ```
   Expected first-build risks: llama.cpp CMake target name/API drift at tag
   b13665 (the JNI shim is unverified), and NDK license acceptance. Fix compile
   errors in `app/src/main/cpp/llama_jni.cpp` against the checked-out headers;
   no app-logic changes should be needed.
7. **Enable USB debugging on the Pixel, connect, and install:**
   ```powershell
   adb devices
   adb install -r android\app\build\outputs\apk\debug\app-debug.apk
   adb shell pm grant com.roadtrip.spike android.permission.RECORD_AUDIO
   # push the GGUF to app-specific external storage (debug path):
   adb push ~/.cache/roadtrip/models/qwen2.5-0.5b-instruct-q4_k_m.gguf /sdcard/Android/data/com.roadtrip.spike/files/models/
   ```
   (In PowerShell use the real Windows path
   `C:\Users\bhara\.cache\...` or the WSL UNC path; create the directory first
   with `adb shell mkdir -p /sdcard/Android/data/com.roadtrip.spike/files/models`.)
8. **Run in airplane mode and collect the measurements in §5:**
   ```powershell
   adb shell cmd connectivity airplane-mode enable
   adb shell am start -n com.roadtrip.spike/.MainActivity
   adb logcat -s RoadTripSpike:* | Tee-Object android\results\run1.logcat
   adb shell dumpsys meminfo com.roadtrip.spike
   adb shell dumpsys thermalservice
   adb shell dumpsys battery
   adb pull /sdcard/Android/data/com.roadtrip.spike/files/metrics/events.jsonl android\results\
   ```
   Also run the TTS offline-voice check in Settings once while online if the
   Pixel has no English offline voice data installed (before turning on
   airplane mode), then repeat the checklist with Wi-Fi/data/Bluetooth off.
9. **Optional pre-JNI SoC probe:** download
   `llama-b13665-bin-android-arm64.tar.gz`, push its `llama-cli`/libs + the
   GGUF to `/data/local/tmp`, and run `llama-bench`/`llama-cli` via
   `adb shell` to get model-load/TTFT numbers before building the app.

## 8. Risks and open questions

- **Unverified JNI shim**: written against llama.cpp b13665 API but never
  compiled; budget the first NDK build for small API fixes.
- **Vosk Android packaging**: `StorageService.unpack` asset layout (including
  the `uuid` file) must match the AAR version; the helper script copies the zip
  contents verbatim. Validate on first launch.
- **llama.cpp Android JNI vs prebuilt CLI**: prebuilt binaries are useful for a
  quick SoC probe but cannot be linked as a JNI library; production path is the
  NDK build.
- **Corridor router accuracy** vs Valhalla (Track F): parity gate in §4.3 is
  mandatory before trusting the phone's detour numbers.
- **Pixel TTS offline voices**: availability depends on the device's installed
  Google TTS language data; verify before the trip while online.
- **APK/asset size**: bundling GGUF (~491 MB) exceeds comfortable debug APK
  sizes; keep it in external files for the spike.
- **Planner not on device yet**: during the spike, plan results are simulated
  and marked as such; only STT/LLM/TTS/SQLite/RAM/latency numbers are real.

## 9. Files created by this task

- `docs/MOBILE_PACKAGING_PLAN.md` — this plan + environment audit.
- `android/README.md`, `android/settings.gradle.kts`, `android/build.gradle.kts`,
  `android/gradle.properties`, `android/.gitignore`.
- `android/app/build.gradle.kts`, manifest, minimal Kotlin app
  (`MainActivity`, `VoiceLoopController`, `LlamaBridge`, `VoskStt`,
  `TtsSpeaker`, `PlannerBridge`, `AssetInstaller`, `MetricsLogger`), JNI shim
  `app/src/main/cpp/{CMakeLists.txt,llama_jni.cpp}`, assets placeholder.
- `android/tools/prepare_assets.py` — copies routepack/POI SQLite, unzips Vosk
  model, writes grammar if missing (no downloads, no repo files outside
  `android/` modified).
