# Android packaging spike (Pixel test)

Status: **skeleton only — not built or run on a device** (no Android SDK/NDK,
Gradle, or adb on the authoring machine). See
[`docs/MOBILE_PACKAGING_PLAN.md`](../docs/MOBILE_PACKAGING_PLAN.md) for the
architecture, environment audit, measurement plan, and exact setup commands.

Minimal offline spike app (`com.roadtrip.spike`, `minSdk 26`, `arm64-v8a`):

- Vosk offline STT (`com.alphacephei:vosk-android`), push-to-talk.
- llama.cpp via JNI (NDK/CMake, pinned llama.cpp `b13665`) for the tiny GGUF
  Query-form parser with optional GBNF grammar.
- Platform `TextToSpeech` for templated replies (prefers a non-network voice).
- Read-only bundled route pack + POI SQLite; no `INTERNET` permission.
- `PlannerBridge` with a **simulated** `StubPlanner` until Track F lands the
  deterministic planner; simulated replies are labelled in UI and logs.
- Local JSONL metrics in the app-specific external `metrics/` dir for
  `adb pull`.

## Asset placement

Assets live under `app/src/main/assets/` (all binaries are gitignored):

| Path | Source | Notes |
|---|---|---|
| `routepack_i5.sqlite` | `data/prepared/routepack_i5.sqlite` | copied once to `filesDir` |
| `pois.sqlite` | `data/prepared/pois.sqlite` | optional |
| `query.gbnf` | `query_gbnf()` from `roadtrip.tool_schema` | text; optional at runtime |
| `model-en-us/**` | extracted `vosk-model-small-en-us-0.15.zip` | directory contents incl. `uuid` |
| `models/*.gguf` | `~/.cache/roadtrip/models/` | optional; debug uses `adb push` to external files dir instead |

Stage assets without downloading anything:

```bash
# from repo root (WSL); copies routepack + pois, exports query.gbnf, unzips Vosk
.venv/bin/python android/tools/prepare_assets.py --vosk-zip ~/.cache/roadtrip/voice/vosk-model-small-en-us-0.15.zip
```

For debug runs, push the model to the device instead of bundling it:

```bash
adb shell mkdir -p /sdcard/Android/data/com.roadtrip.spike/files/models
adb push ~/.cache/roadtrip/models/qwen2.5-0.5b-instruct-q4_k_m.gguf /sdcard/Android/data/com.roadtrip.spike/files/models/
```

## Build commands (first-time setup not done here)

Prerequisites: JDK 17+ (JDK 21 present), Android command-line tools with
`platform-tools`, `platforms;android-35`, `build-tools;35.0.0`,
`ndk;27.0.12077973`, `cmake;3.22.1`, Gradle 8.9 (or Android Studio), and a
llama.cpp checkout at tag `b13665`:

```bash
git clone --recursive --depth 1 --branch b13665 https://github.com/ggml-org/llama.cpp ~/src/llama.cpp
```

From `android/`:

```bash
# local.properties: sdk.dir=/path/to/Android/Sdk
gradle wrapper --gradle-version 8.9        # generates gradlew + wrapper jar
./gradlew -PllamaCppDir=$HOME/src/llama.cpp assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell pm grant com.roadtrip.spike android.permission.RECORD_AUDIO
```

First build needs network for Gradle/Kotlin/Vosk artifacts and the llama.cpp
source; runtime needs none. If `llama_jni.cpp` fails to compile against the
checked-out llama.cpp headers, adjust the C API calls there (the JNI shim has
not been compiled yet).

## Using the app

1. Grant microphone permission when asked.
2. First launch copies the SQLite assets; Vosk model unpack happens on first
   STT use (assets `model-en-us/` required).
3. Text box + **Ask** runs the loop on typed text; **Hold to talk** records a
   push-to-talk utterance; **LLM probe** runs canned prompts for timing;
   metrics appear in the log and in
   `/sdcard/Android/data/com.roadtrip.spike/files/metrics/events.jsonl`.
4. No internet permission is declared; run in airplane mode for all
   measurements.
