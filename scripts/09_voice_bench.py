#!/usr/bin/env python3
"""Voice feasibility measurement bed for Milestone C (offline STT + TTS).

Measures Piper TTS (synthesis latency, audio duration, process RSS/CPU) and
Vosk offline STT (WER, p50/p95 time-to-final-transcript, RTF, RSS/CPU, intent
preservation through the deterministic rule parser) on ~50 utterances taken
from ``data/scenarios.json`` and ``data/parser_breadth.json`` (read-only).

No live microphone or audio device is needed: Piper synthesizes WAV files to
``~/.cache/roadtrip/voice/wav/``; synthetic highway noise is mixed at one or
more RMS-based SNR levels; Vosk decodes the WAVs in chunked "streaming" mode.

Usage:
  .venv/bin/python scripts/09_voice_bench.py
  .venv/bin/python scripts/09_voice_bench.py --max-clips 50 --force-synth \
      --snr 10 5 --out docs/results/voice_bench.json

Everything downloaded stays outside Git under ``~/.cache/roadtrip/voice/``:
  vosk-model-small-en-us-0.15/   (Apache-2.0, ~71 MB extracted)
  piper/                         (Piper 2023.11.14-2 linux x86_64, ~73 MB)
  en_US-lessac-medium.onnx(.json) (~63 MB voice)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import resource
import shutil
import statistics
import subprocess
import sys
import time
import wave
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
VOICE_DIR = Path.home() / ".cache" / "roadtrip" / "voice"
VOSK_MODEL_DIR = VOICE_DIR / "vosk-model-small-en-us-0.15"
PIPER_DIR = VOICE_DIR / "piper"
PIPER_BIN = PIPER_DIR / "piper"
PIPER_MODEL = VOICE_DIR / "en_US-lessac-medium.onnx"
WAV_DIR = VOICE_DIR / "wav"
TARGET_SR = 16000
DEFAULT_SNR_DB = (10.0, 5.0)
DEFAULT_MAX_CLIPS = 50
DEFAULT_SEED = 20261223
CHUNK_MS = 160
PIPER_RELEASE = "2023.11.14-2"

_INTENT_FIELDS = (
    "op",
    "category",
    "lookahead_min",
    "max_detour_min",
    "no_backtrack",
    "require_restroom",
    "require_vegetarian",
    "prefer_vegetarian",
    "min_alternatives",
    "prefer_cluster",
    "prefer_staffed",
    "stop_duration_min",
    "arrive_by_min",
    "precedences",
    "preferences",
    "steps",
)

# ---------------------------------------------------------------------------
# Pure helpers (covered by tests/test_voice_bench.py; no models/audio needed)
# ---------------------------------------------------------------------------

_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = ("twenty thirty forty fifty sixty seventy eighty ninety".split())


def int_to_words(n: int) -> list[str]:
    """Convert a non-negative integer (<= 9999) to English words (no 'and')."""
    if n < 0:
        return ["minus", *int_to_words(-n)]
    if n < 20:
        return [_ONES[n]]
    if n < 100:
        tens, rem = divmod(n, 10)
        return [_TENS[tens - 2]] + ([_ONES[rem]] if rem else [])
    if n < 1000:
        hundreds, rem = divmod(n, 100)
        return [_ONES[hundreds], "hundred"] + (int_to_words(rem) if rem else [])
    if n < 10000:
        thousands, rem = divmod(n, 1000)
        return [_ONES[thousands], "thousand"] + (int_to_words(rem) if rem else [])
    return [str(n)]


def normalize_tokens(text: str) -> list[str]:
    """Normalize text for WER: lowercase, strip punctuation, digits -> words.

    Apostrophes are removed before tokenizing (``don't`` -> ``dont``) and
    hyphens/dashes split tokens (``I-5`` -> ``i five``, matching "eye five").
    Bare integers and simple decimals like ``0.5`` become English words so
    ``20`` and ``twenty`` compare equal across Vosk's number formatting.
    """
    cleaned = text.lower().replace("'", "").replace("\u2019", "")
    cleaned = re.sub(r"[^a-z0-9.]+", " ", cleaned)
    tokens: list[str] = []
    for tok in cleaned.split():
        tok = tok.strip(".")
        if not tok:
            continue
        if re.fullmatch(r"\d+", tok) and len(tok) <= 4:
            tokens.extend(int_to_words(int(tok)))
        elif re.fullmatch(r"\d+\.\d+", tok):
            whole, _, frac = tok.partition(".")
            if len(whole) <= 4:
                tokens.extend(int_to_words(int(whole)))
            else:
                tokens.append(whole)
            tokens.append("point")
            for digit in frac:
                tokens.append(_ONES[int(digit)])
        else:
            tokens.extend(part for part in re.split(r"[.]+", tok) if part)
    return tokens


def edit_distance(ref: Sequence[str], hyp: Sequence[str]) -> int:
    """Levenshtein distance between two token sequences."""
    if not ref:
        return len(hyp)
    if not hyp:
        return len(ref)
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, start=1):
        cur = [i]
        for j, h in enumerate(hyp, start=1):
            cost = 0 if r == h else 1
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
        prev = cur
    return prev[-1]


def word_error_rate(reference: str, hypothesis: str) -> float:
    """Word error rate (edit distance / reference token count) after normalization."""
    ref = normalize_tokens(reference)
    hyp = normalize_tokens(hypothesis)
    if not ref:
        return 0.0 if not hyp else float(len(hyp))
    return edit_distance(ref, hyp) / len(ref)


def word_counts(reference: str, hypothesis: str) -> tuple[int, int, int]:
    """Return (substitutions, deletions, insertions) via a simple alignment."""
    ref = normalize_tokens(reference)
    hyp = normalize_tokens(hypothesis)
    n, m = len(ref), len(hyp)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        dp[i][0] = i
    for j in range(m + 1):
        dp[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            dp[i][j] = min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost)
    subs = dels = ins = 0
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and dp[i][j] == dp[i - 1][j - 1] + (0 if ref[i - 1] == hyp[j - 1] else 1):
            if ref[i - 1] != hyp[j - 1]:
                subs += 1
            i -= 1
            j -= 1
        elif i > 0 and dp[i][j] == dp[i - 1][j] + 1:
            dels += 1
            i -= 1
        else:
            ins += 1
            j -= 1
    return subs, dels, ins


def percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return float(ordered[idx])


def rms(samples: np.ndarray) -> float:
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return 0.0
    return float(math.sqrt(float(np.mean(arr * arr))))


def mix_at_snr(signal: np.ndarray, noise: np.ndarray, snr_db: float) -> np.ndarray:
    """Mix int16 signal + noise scaled so RMS(signal)/RMS(noise) = 10^(snr_db/20).

    Returns clipped int16 samples. Empty signal returns an empty int16 array;
    zero-RMS signal is returned clipped unchanged; zero-RMS noise raises.
    """
    sig = np.asarray(signal, dtype=np.float64)
    noi = np.asarray(noise, dtype=np.float64)
    if sig.shape != noi.shape:
        raise ValueError(f"signal/noise length mismatch: {sig.shape} vs {noi.shape}")
    if sig.size == 0:
        return np.zeros(0, dtype=np.int16)
    sig_rms = rms(sig)
    if sig_rms == 0.0:
        return np.clip(np.round(sig), -32768, 32767).astype(np.int16)
    noi_rms = rms(noi)
    if noi_rms == 0.0:
        raise ValueError("noise array has zero RMS")
    scale = sig_rms / (noi_rms * (10.0 ** (snr_db / 20.0)))
    mixed = sig + noi * scale
    return np.clip(np.round(mixed), -32768, 32767).astype(np.int16)


def generate_highway_noise(n_samples: int, sample_rate: int, *, seed: int = 0) -> np.ndarray:
    """Deterministic stationary synthetic road noise (pink-ish, low-passed).

    Not a recording: shaped Gaussian noise with 1/sqrt(f) tilt and a soft
    1.2 kHz low-pass to approximate tire/wind rumble; normalized to ~-20 dBFS.
    """
    if n_samples <= 0:
        return np.zeros(0, dtype=np.int16)
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(n_samples)
    if n_samples < 4:
        shaped = white
    else:
        spec = np.fft.rfft(white)
        freqs = np.fft.rfftfreq(n_samples, d=1.0 / sample_rate)
        tilt = 1.0 / np.sqrt(np.maximum(freqs, 20.0) / 20.0)
        lowpass = 1.0 / (1.0 + (freqs / 1200.0) ** 2)
        spec = spec * tilt * lowpass
        shaped = np.fft.irfft(spec, n=n_samples)
    level = rms(shaped)
    if level > 0:
        shaped = shaped * (32768.0 * 0.1 / level)
    return np.clip(np.round(shaped), -32768, 32767).astype(np.int16)


def resample_linear(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Linear-interpolation resample of int16 mono samples to ``dst_rate``."""
    arr = np.asarray(samples, dtype=np.float64)
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("sample rates must be positive")
    if src_rate == dst_rate or arr.size == 0:
        return np.clip(np.round(arr), -32768, 32767).astype(np.int16) if arr.size else np.zeros(0, dtype=np.int16)
    new_len = max(1, int(round(arr.size * dst_rate / src_rate)))
    old_idx = np.arange(new_len, dtype=np.float64) * (src_rate / dst_rate)
    old_idx = np.clip(old_idx, 0.0, arr.size - 1.0)
    out = np.interp(old_idx, np.arange(arr.size, dtype=np.float64), arr)
    return np.clip(np.round(out), -32768, 32767).astype(np.int16)


def read_wav(path: str | Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        channels = w.getnchannels()
        width = w.getsampwidth()
        rate = w.getframerate()
        n_frames = w.getnframes()
        raw = w.readframes(n_frames)
    if width != 2:
        raise ValueError(f"expected 16-bit PCM wav, got sample width {width}")
    arr = np.frombuffer(raw, dtype="<i2")
    if channels > 1:
        arr = arr.reshape(-1, channels).mean(axis=1).astype(np.int16)
    return arr.copy(), int(rate)


def write_wav(path: str | Path, samples: np.ndarray, sample_rate: int) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = np.asarray(samples, dtype="<i2").tobytes()
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes(data)


def is_valid_wav(path: str | Path) -> bool:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnchannels() >= 1 and w.getsampwidth() == 2 and w.getnframes() > 0
    except Exception:  # noqa: BLE001
        return False


def _measure_condition_snr_db(clean: np.ndarray, noisy: np.ndarray) -> float:
    """Empirical SNR of a noisy mix vs its clean source (both int16)."""
    signal = np.asarray(clean, dtype=np.float64)
    noise = np.asarray(noisy, dtype=np.float64) - signal
    sig_rms = rms(signal)
    noi_rms = rms(noise)
    if noi_rms == 0 or sig_rms == 0:
        return float("inf")
    return 20.0 * math.log10(sig_rms / noi_rms)


# ---------------------------------------------------------------------------
# Utterance pool (read-only from data/*.json)
# ---------------------------------------------------------------------------


@dataclass
class Utterance:
    id: str
    text: str
    expected_op: str
    expected_category: str | None
    check_fields: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    source: str = "breadth"


def _text_key(text: str) -> str:
    return " ".join(normalize_tokens(text))


def load_utterance_pool(
    scenarios_path: Path | None = None, breadth_path: Path | None = None
) -> list[Utterance]:
    sc_path = scenarios_path or ROOT / "data" / "scenarios.json"
    br_path = breadth_path or ROOT / "data" / "parser_breadth.json"
    pool: list[Utterance] = []
    for item in json.loads(sc_path.read_text(encoding="utf-8")):
        expect = item.get("expect", {})
        pool.append(
            Utterance(
                id=item["id"],
                text=item["text"],
                expected_op=expect.get("op", "clarify"),
                expected_category=expect.get("category"),
                check_fields=dict(expect.get("fields") or {}),
                tags=["scenario"],
                source="scenario",
            )
        )
    for item in json.loads(br_path.read_text(encoding="utf-8")):
        expect = item.get("expect", {})
        pool.append(
            Utterance(
                id=item["id"],
                text=item.get("text", ""),
                expected_op=expect.get("op", "clarify"),
                expected_category=expect.get("category"),
                check_fields=dict(expect.get("fields") or {}),
                tags=list(item.get("tags") or ()),
                source="breadth",
            )
        )
    return pool


def select_utterances(
    scenarios_path: Path | None = None,
    breadth_path: Path | None = None,
    *,
    max_clips: int = DEFAULT_MAX_CLIPS,
) -> list[Utterance]:
    """Deterministic ~50-clip selection covering scenarios + parser breadth.

    Order: all scenario phrases, then all negation-tagged breadth phrases, then
    round-robin across remaining (op, category) groups so fuel/food/cafe/
    restroom/sequence/preference/clarify and number-bearing phrases are all
    represented without random sampling.
    """
    pool = load_utterance_pool(scenarios_path, breadth_path)
    scenarios = [u for u in pool if u.source == "scenario"]
    breadth = [u for u in pool if u.source == "breadth"]
    chosen: list[Utterance] = []
    seen: set[str] = set()

    def add(u: Utterance) -> bool:
        key = _text_key(u.text)
        if not key or key in seen:
            return False
        seen.add(key)
        chosen.append(u)
        return True

    for u in scenarios:
        add(u)
    for u in breadth:
        if "negation" in u.tags:
            add(u)

    groups: dict[tuple[str, str], list[Utterance]] = {}
    for u in breadth:
        if _text_key(u.text) in seen:
            continue
        groups.setdefault((u.expected_op, u.expected_category or "-"), []).append(u)

    while len(chosen) < max_clips and groups:
        for key in list(groups.keys()):
            if len(chosen) >= max_clips:
                break
            bucket = groups.get(key)
            if not bucket:
                groups.pop(key, None)
                continue
            u = bucket.pop(0)
            add(u)
            if not bucket:
                groups.pop(key, None)
    return chosen[:max_clips]


# ---------------------------------------------------------------------------
# Process / resource helpers
# ---------------------------------------------------------------------------


def read_proc_status() -> dict[str, float]:
    """Return VmRSS/VmHWM (MB) for the current process on Linux; {} elsewhere."""
    out: dict[str, float] = {}
    status = Path("/proc/self/status")
    if not status.exists():
        return out
    try:
        for line in status.read_text(encoding="utf-8").splitlines():
            if line.startswith(("VmRSS:", "VmHWM:")):
                key, _, rest = line.partition(":")
                out[key] = int(rest.strip().split()[0]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return out


def _path_size_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    if path.is_file():
        return path.stat().st_size / 1e6
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) / 1e6


def _dir_kb(path: Path) -> float | None:
    return round(_path_size_mb(path) * 1000.0, 1) if path.exists() else None


def _summarize_ms(values: Sequence[float]) -> dict[str, float | None]:
    nums = [float(v) for v in values if v is not None]
    if not nums:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None}
    return {
        "n": len(nums),
        "p50": round(percentile(nums, 50) or 0.0, 2),
        "p95": round(percentile(nums, 95) or 0.0, 2),
        "mean": round(statistics.fmean(nums), 2),
        "min": round(min(nums), 2),
        "max": round(max(nums), 2),
    }


# ---------------------------------------------------------------------------
# Piper TTS
# ---------------------------------------------------------------------------


def _piper_env() -> dict[str, str]:
    env = os.environ.copy()
    ld = str(PIPER_DIR)
    if env.get("LD_LIBRARY_PATH"):
        env["LD_LIBRARY_PATH"] = ld + ":" + env["LD_LIBRARY_PATH"]
    else:
        env["LD_LIBRARY_PATH"] = ld
    return env


def check_voice_env() -> list[str]:
    problems: list[str] = []
    if not VOSK_MODEL_DIR.exists():
        problems.append(f"missing Vosk model dir: {VOSK_MODEL_DIR}")
    if not PIPER_BIN.exists():
        problems.append(f"missing Piper binary: {PIPER_BIN}")
    if not PIPER_MODEL.exists():
        problems.append(f"missing Piper voice model: {PIPER_MODEL}")
    try:
        import vosk  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        problems.append(f"vosk python package not importable: {exc}")
    return problems


def synthesize_piper(
    text: str,
    out_path: Path,
    *,
    piper_bin: Path = PIPER_BIN,
    model: Path = PIPER_MODEL,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run the Piper CLI once on ``text``, write ``out_path``, return timings."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [
                str(piper_bin),
                "--model",
                str(model),
                "--output_file",
                str(out_path),
                "--quiet",
            ],
            input=text.encode("utf-8"),
            capture_output=True,
            check=False,
            timeout=timeout,
            env=_piper_env(),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "latency_ms": (time.perf_counter() - t0) * 1000.0}
    latency_ms = (time.perf_counter() - t0) * 1000.0
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_ms = (
        (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    ) * 1000.0
    if proc.returncode != 0 or not out_path.exists():
        err = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        return {"ok": False, "error": err, "latency_ms": latency_ms, "cpu_ms": cpu_ms}
    samples, rate = read_wav(out_path)
    if len(samples) == 0:
        return {"ok": False, "error": "piper produced empty audio", "latency_ms": latency_ms, "cpu_ms": cpu_ms}
    audio_ms = len(samples) / rate * 1000.0
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "cpu_ms": cpu_ms,
        "audio_ms": audio_ms,
        "sample_rate": rate,
        "rtf": latency_ms / audio_ms if audio_ms > 0 else None,
        "bytes": out_path.stat().st_size,
    }


def measure_tts_batch(utterances: Sequence[Utterance], *, max_clips: int = 12) -> dict[str, Any]:
    """Warm-process Piper throughput: one CLI process synthesizes N lines."""
    subset = list(utterances[:max_clips])
    if not subset:
        return {"ok": False, "error": "no utterances"}
    tmp = VOICE_DIR / "wav" / "_tts_batch_tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [
                str(PIPER_BIN),
                "--model",
                str(PIPER_MODEL),
                "--output_dir",
                str(tmp),
                "--quiet",
            ],
            input=("\n".join(u.text for u in subset) + "\n").encode("utf-8"),
            capture_output=True,
            check=False,
            timeout=180.0,
            env=_piper_env(),
        )
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": str(exc)}
    total_ms = (time.perf_counter() - t0) * 1000.0
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_ms = (
        (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    ) * 1000.0
    wavs = sorted(tmp.glob("*.wav"))
    audio_ms = 0.0
    for w in wavs:
        s, r = read_wav(w)
        audio_ms += len(s) / r * 1000.0
    shutil.rmtree(tmp, ignore_errors=True)
    if proc.returncode != 0 or not wavs:
        return {
            "ok": False,
            "error": proc.stderr.decode("utf-8", errors="replace").strip() or f"no wavs (exit {proc.returncode})",
            "total_ms": total_ms,
        }
    return {
        "ok": True,
        "clips": len(subset),
        "total_ms": round(total_ms, 2),
        "per_utterance_ms": round(total_ms / len(subset), 2),
        "cpu_ms_total": round(cpu_ms, 2),
        "cpu_ms_per_utterance": round(cpu_ms / len(subset), 2),
        "audio_ms_total": round(audio_ms, 2),
        "rtf": round(total_ms / audio_ms, 4) if audio_ms > 0 else None,
        "includes_model_load": True,
    }


# ---------------------------------------------------------------------------
# Vosk STT
# ---------------------------------------------------------------------------

def load_vosk_model() -> tuple[Any, dict[str, Any]]:
    from vosk import Model, SetLogLevel  # type: ignore[import-not-found]

    SetLogLevel(-1)
    status_before = read_proc_status()
    cpu0 = time.process_time()
    t0 = time.perf_counter()
    model = Model(str(VOSK_MODEL_DIR))
    load_ms = (time.perf_counter() - t0) * 1000.0
    cpu_ms = (time.process_time() - cpu0) * 1000.0
    status_after = read_proc_status()
    info = {
        "load_ms": round(load_ms, 2),
        "load_cpu_ms": round(cpu_ms, 2),
        "rss_before_mb": round(status_before.get("VmRSS", 0.0), 2) if status_before else None,
        "rss_after_model_mb": round(status_after.get("VmRSS", 0.0), 2) if status_after else None,
        "peak_rss_mb": round(status_after.get("VmHWM", 0.0), 2) if status_after else None,
        "rss_delta_mb": (
            round(status_after.get("VmRSS", 0.0) - status_before.get("VmRSS", 0.0), 2)
            if status_after and status_before
            else None
        ),
    }
    return model, info


def vosk_transcribe(
    model: Any,
    pcm: np.ndarray,
    *,
    sample_rate: int = TARGET_SR,
    chunk_ms: int = CHUNK_MS,
) -> dict[str, Any]:
    """Chunked file decode; returns transcript + time-to-final-transcript ms."""
    from vosk import KaldiRecognizer  # type: ignore[import-not-found]

    rec = KaldiRecognizer(model, sample_rate)
    pcm_bytes = np.asarray(pcm, dtype="<i2").tobytes()
    chunk_frames = max(1, int(sample_rate * chunk_ms / 1000))
    chunk_bytes = chunk_frames * 2
    segments: list[str] = []
    cpu0 = time.process_time()
    t0 = time.perf_counter()
    off = 0
    while off < len(pcm_bytes):
        block = pcm_bytes[off : off + chunk_bytes]
        off += chunk_bytes
        if rec.AcceptWaveform(block):
            seg = json.loads(rec.Result())
            txt = str(seg.get("text", "")).strip()
            if txt:
                segments.append(txt)
    t_last = time.perf_counter()
    final = json.loads(rec.FinalResult())
    txt = str(final.get("text", "")).strip()
    if txt:
        segments.append(txt)
    t_end = time.perf_counter()
    cpu_ms = (time.process_time() - cpu0) * 1000.0
    return {
        "text": " ".join(segments).strip(),
        "decode_ms": (t_end - t0) * 1000.0,
        "tail_ms": (t_end - t_last) * 1000.0,
        "cpu_ms": cpu_ms,
    }


# ---------------------------------------------------------------------------
# Parser intent preservation
# ---------------------------------------------------------------------------


def _field_matches(key: str, expected: Any, actual: Any) -> bool:
    if expected is None and key in ("require_restroom", "require_vegetarian"):
        return actual in (None, False)
    return actual == expected


def parse_intent(text: str) -> dict[str, Any]:
    """Parse a transcript with the deterministic rule parser (imported lazily)."""
    src_root = str(ROOT / "src")
    if src_root not in sys.path:
        sys.path.insert(0, src_root)
    from roadtrip.parser import parse as rule_parse  # noqa: PLC0415

    t0 = time.perf_counter()
    q = rule_parse(text)
    parse_ms = (time.perf_counter() - t0) * 1000.0
    return {"query": q, "parse_ms": parse_ms}


def evaluate_transcript(
    utt: Utterance,
    transcript: str,
    baseline_intent: dict[str, Any],
) -> dict[str, Any]:
    parsed = parse_intent(transcript)
    q = parsed["query"]
    op_ok = q.op == utt.expected_op
    cat_ok: bool | None = None
    if utt.expected_category is not None:
        cat_ok = q.category == utt.expected_category
    fields_ok: bool | None = None
    bad_fields: dict[str, Any] = {}
    if utt.check_fields:
        fields_ok = True
        for key, expected in utt.check_fields.items():
            actual = getattr(q, key, object())
            if not _field_matches(key, expected, actual):
                fields_ok = False
                bad_fields[key] = {"expected": expected, "actual": actual}
    origin = baseline_intent["query"]
    changed = any(getattr(q, f, None) != getattr(origin, f, None) for f in _INTENT_FIELDS)
    return {
        "op_ok": op_ok,
        "cat_ok": cat_ok,
        "fields_ok": fields_ok,
        "bad_fields": bad_fields,
        "parsed_op": q.op,
        "parsed_category": q.category,
        "parse_ms": parsed["parse_ms"],
        "intent_changed": changed,
    }


# ---------------------------------------------------------------------------
# Main bench
# ---------------------------------------------------------------------------


def run_bench(args: argparse.Namespace) -> dict[str, Any]:
    if args.self_check:
        problems = check_voice_env()
        print(json.dumps({"voice_dir": str(VOICE_DIR), "problems": problems}, indent=2))
        if problems:
            print(
                "Setup:\n"
                "  uv pip install --python .venv/bin/python vosk\n"
                f"  cd {VOICE_DIR}\n"
                "  curl -LO https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip\n"
                "  python3 -m zipfile -e vosk-model-small-en-us-0.15.zip .\n"
                f"  curl -LO https://github.com/rhasspy/piper/releases/download/{PIPER_RELEASE}/piper_linux_x86_64.tar.gz\n"
                "  tar -xzf piper_linux_x86_64.tar.gz\n"
                "  curl -LO https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx\n"
                "  curl -LO https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json"
            )
        return {"problems": problems}

    utterances = select_utterances(max_clips=args.max_clips)
    if not utterances:
        raise SystemExit("no utterances selected (check data/scenarios.json and data/parser_breadth.json)")

    WAV_DIR.mkdir(parents=True, exist_ok=True)
    snr_levels = [float(s) for s in args.snr]
    tts_available = PIPER_BIN.exists() and PIPER_MODEL.exists()
    if not args.skip_tts and not tts_available:
        print(f"[warn] Piper missing; reusing cached WAVs under {WAV_DIR}")
    if tts_available and not args.skip_tts:
        shutil.rmtree(WAV_DIR / "_tts_batch_tmp", ignore_errors=True)

    # ---- TTS phase ----
    tts_rows: list[dict[str, Any]] = []
    wav_paths: dict[str, Path] = {}
    tts_errors: list[dict[str, Any]] = []
    for utt in utterances:
        wav_path = WAV_DIR / f"{utt.id}.wav"
        row: dict[str, Any] = {"id": utt.id}
        if is_valid_wav(wav_path) and not args.force_synth:
            row["cached"] = True
            wav_paths[utt.id] = wav_path
            tts_rows.append(row)
            continue
        if args.skip_tts or not tts_available:
            if is_valid_wav(wav_path):
                row["cached"] = True
                wav_paths[utt.id] = wav_path
            else:
                row["error"] = "missing wav and TTS disabled/unavailable"
                tts_errors.append({"id": utt.id, "error": row["error"]})
            tts_rows.append(row)
            continue
        res = synthesize_piper(utt.text, wav_path)
        if res.get("ok"):
            row.update(res)
            row["cached"] = False
            wav_paths[utt.id] = wav_path
        else:
            row.update({"ok": False, "error": res.get("error")})
            tts_errors.append({"id": utt.id, "error": res.get("error")})
        tts_rows.append(row)

    measured_tts = [r for r in tts_rows if r.get("ok") and not r.get("cached")]
    tts_summary: dict[str, Any] = {
        "clips_total": len(utterances),
        "clips_synthesized": len(measured_tts),
        "clips_cached_reused": sum(1 for r in tts_rows if r.get("cached")),
        "errors": tts_errors,
        "cold_cli": {
            "description": "one Piper CLI invocation per clip (includes process + voice load)",
            "latency_ms": _summarize_ms([r["latency_ms"] for r in measured_tts]),
            "cpu_ms": _summarize_ms([r["cpu_ms"] for r in measured_tts]),
            "audio_ms": _summarize_ms([r["audio_ms"] for r in measured_tts]),
            "rtf_p50": round(percentile([r["rtf"] for r in measured_tts if r.get("rtf")], 50) or 0.0, 4)
            if measured_tts
            else None,
        },
    }
    if measured_tts or args.force_synth:
        batch = measure_tts_batch(utterances, max_clips=min(12, len(utterances)))
        tts_summary["warm_batch"] = batch
        batch_cpu = batch.get("cpu_ms_total")
        batch_clips = batch.get("clips")
        tts_summary["warm_batch_per_clip_cpu_ms"] = (
            round(batch_cpu / batch_clips, 2) if batch.get("ok") and batch_clips else None
        )
    child_usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    tts_summary["child_peak_rss_mb"] = round(child_usage.ru_maxrss / 1024.0, 2)

    # ---- Vosk phase ----
    problems = [p for p in check_voice_env() if "Piper" not in p]
    if problems:
        raise SystemExit(
            "Vosk environment incomplete: " + "; ".join(problems) + "\nRun `09_voice_bench.py --self-check` for setup."
        )
    model, model_info = load_vosk_model()

    baseline_parses: dict[str, dict[str, Any]] = {}
    for utt in utterances:
        baseline_parses[utt.id] = parse_intent(utt.text)

    conditions: dict[str, Any] = {}
    condition_specs: list[tuple[str, float | None]] = [("clean", None)]
    for snr in snr_levels:
        condition_specs.append((f"noise_{snr:g}db", snr))

    # Decode clean + noisy conditions. Noise mixes resampled clean audio at 16k.
    for cond_name, snr_db in condition_specs:
        rows: list[dict[str, Any]] = []
        wers: list[float] = []
        corpus_edits = 0
        corpus_ref_tokens = 0
        decode_ms_list: list[float] = []
        tail_ms_list: list[float] = []
        cpu_ms_list: list[float] = []
        rtf_list: list[float] = []
        audio_ms_list: list[float] = []
        op_ok_n = op_total = 0
        cat_ok_n = cat_total = 0
        field_ok_n = field_total = 0
        changed_n = 0
        perfect_n = 0
        parse_ms_list: list[float] = []
        condition_noise_stats: dict[str, Any] = {}

        for idx, utt in enumerate(utterances):
            wav_path = wav_paths.get(utt.id)
            if wav_path is None or not wav_path.exists():
                continue
            pcm_native, native_sr = read_wav(wav_path)
            pcm16 = resample_linear(pcm_native, native_sr, TARGET_SR)
            audio_ms = len(pcm16) / TARGET_SR * 1000.0

            if snr_db is None:
                pcm_eval = pcm16
            else:
                seed = (args.seed + zlib.crc32(utt.id.encode("utf-8")) + int(round(snr_db * 10))) & 0xFFFFFFFF
                noise = generate_highway_noise(len(pcm16), TARGET_SR, seed=seed)
                pcm_eval = mix_at_snr(pcm16, noise, snr_db)
                measured_snr = _measure_condition_snr_db(pcm16, pcm_eval)
                condition_noise_stats.setdefault("measured_snr_db", []).append(measured_snr)
                noisy_dir = WAV_DIR / f"noise_{snr_db:g}db"
                noisy_dir.mkdir(parents=True, exist_ok=True)
                write_wav(noisy_dir / f"{utt.id}.wav", pcm_eval, TARGET_SR)

            # Warmup once per condition on the first clip; not counted in stats.
            if idx == 0:
                vosk_transcribe(model, pcm_eval, sample_rate=TARGET_SR)

            res = vosk_transcribe(model, pcm_eval, sample_rate=TARGET_SR)
            transcript = res["text"]
            wer = word_error_rate(utt.text, transcript)
            subs, dels, ins = word_counts(utt.text, transcript)
            ref_tokens = len(normalize_tokens(utt.text))
            corpus_edits += subs + dels + ins
            corpus_ref_tokens += ref_tokens
            wers.append(wer)
            if wer == 0.0:
                perfect_n += 1
            decode_ms_list.append(res["decode_ms"])
            tail_ms_list.append(res["tail_ms"])
            cpu_ms_list.append(res["cpu_ms"])
            audio_ms_list.append(audio_ms)
            rtf_list.append(res["decode_ms"] / audio_ms if audio_ms > 0 else 0.0)

            intent = evaluate_transcript(utt, transcript, baseline_parses[utt.id])
            op_total += 1
            op_ok_n += int(intent["op_ok"])
            if intent["cat_ok"] is not None:
                cat_total += 1
                cat_ok_n += int(intent["cat_ok"])
            if intent["fields_ok"] is not None:
                field_total += 1
                field_ok_n += int(intent["fields_ok"])
            changed_n += int(intent["intent_changed"])
            parse_ms_list.append(intent["parse_ms"])

            rows.append(
                {
                    "id": utt.id,
                    "text": utt.text,
                    "transcript": transcript,
                    "wer": round(wer, 4),
                    "subs": subs,
                    "dels": dels,
                    "ins": ins,
                    "ref_tokens": ref_tokens,
                    "audio_ms": round(audio_ms, 1),
                    "decode_ms": round(res["decode_ms"], 2),
                    "tail_ms": round(res["tail_ms"], 2),
                    "cpu_ms": round(res["cpu_ms"], 2),
                    "rtf": round(rtf_list[-1], 4),
                    "expected_op": utt.expected_op,
                    "expected_category": utt.expected_category,
                    "parsed_op": intent["parsed_op"],
                    "parsed_category": intent["parsed_category"],
                    "op_ok": intent["op_ok"],
                    "cat_ok": intent["cat_ok"],
                    "fields_ok": intent["fields_ok"],
                    "bad_fields": intent["bad_fields"],
                    "intent_changed": intent["intent_changed"],
                    "parse_ms": round(intent["parse_ms"], 3),
                }
            )

        n = len(rows)
        corpus_wer = (corpus_edits / corpus_ref_tokens) if corpus_ref_tokens else None
        noise_summary = None
        if condition_noise_stats.get("measured_snr_db"):
            snrs = condition_noise_stats["measured_snr_db"]
            noise_summary = {
                "target_snr_db": snr_db,
                "measured_snr_db_p50": round(percentile(snrs, 50) or 0.0, 2),
                "measured_snr_db_mean": round(statistics.fmean(snrs), 2),
            }
        conditions[cond_name] = {
            "noise": noise_summary,
            "summary": {
                "clips": n,
                "corpus_wer": round(corpus_wer, 4) if corpus_wer is not None else None,
                "mean_clip_wer": round(statistics.fmean(wers), 4) if wers else None,
                "median_clip_wer": round(statistics.median(wers), 4) if wers else None,
                "perfect_clip_rate": round(perfect_n / n, 4) if n else None,
                "edits": {"substitutions": sum(r["subs"] for r in rows), "deletions": sum(r["dels"] for r in rows), "insertions": sum(r["ins"] for r in rows)},
                "decode_ms": _summarize_ms(decode_ms_list),
                "tail_ms": _summarize_ms(tail_ms_list),
                "cpu_ms": _summarize_ms(cpu_ms_list),
                "audio_ms": _summarize_ms(audio_ms_list),
                "rtf": {
                    "p50": round(percentile(rtf_list, 50) or 0.0, 4) if rtf_list else None,
                    "p95": round(percentile(rtf_list, 95) or 0.0, 4) if rtf_list else None,
                    "mean": round(statistics.fmean(rtf_list), 4) if rtf_list else None,
                },
                "intent": {
                    "op_accuracy": round(op_ok_n / op_total, 4) if op_total else None,
                    "op_correct": op_ok_n,
                    "category_accuracy": round(cat_ok_n / cat_total, 4) if cat_total else None,
                    "category_correct": cat_ok_n,
                    "category_total": cat_total,
                    "field_accuracy": round(field_ok_n / field_total, 4) if field_total else None,
                    "field_correct": field_ok_n,
                    "field_total": field_total,
                    "intent_changed_vs_original_parse": changed_n,
                    "rule_parse_ms": _summarize_ms(parse_ms_list),
                },
            },
            "clips": rows,
        }

    # Baseline rule-parser accuracy on the original (clean text) utterances.
    base_op = base_cat = base_cat_total = base_field = base_field_total = 0
    for utt in utterances:
        q = baseline_parses[utt.id]["query"]
        base_op += int(q.op == utt.expected_op)
        if utt.expected_category is not None:
            base_cat_total += 1
            base_cat += int(q.category == utt.expected_category)
        if utt.check_fields:
            base_field_total += 1
            ok = all(_field_matches(k, exp, getattr(q, k, object())) for k, exp in utt.check_fields.items())
            base_field += int(ok)
    parser_baseline = {
        "clips": len(utterances),
        "op_accuracy": round(base_op / len(utterances), 4) if utterances else None,
        "category_accuracy": round(base_cat / base_cat_total, 4) if base_cat_total else None,
        "field_accuracy": round(base_field / base_field_total, 4) if base_field_total else None,
        "rule_parse_ms": _summarize_ms([baseline_parses[u.id]["parse_ms"] for u in utterances]),
        "note": "rule parser on original dataset text (no STT); some breadth cases are tagged llm_rescue/rule_silent_miss and are expected to miss.",
    }

    # Top failure examples (clean + each noise condition merged, WER desc).
    failure_rows: list[dict[str, Any]] = []
    for cond_name, cond in conditions.items():
        for row in cond["clips"]:
            if row["wer"] > 0 or not row["op_ok"] or row["intent_changed"]:
                failure_rows.append(
                    {
                        "condition": cond_name,
                        "id": row["id"],
                        "text": row["text"],
                        "transcript": row["transcript"],
                        "wer": row["wer"],
                        "subs": row["subs"],
                        "dels": row["dels"],
                        "ins": row["ins"],
                        "expected_op": row["expected_op"],
                        "parsed_op": row["parsed_op"],
                        "expected_category": row["expected_category"],
                        "parsed_category": row["parsed_category"],
                        "op_ok": row["op_ok"],
                        "cat_ok": row["cat_ok"],
                        "intent_changed": row["intent_changed"],
                    }
                )
    failure_rows.sort(key=lambda r: (-r["wer"], r["condition"], r["id"]))

    status_after_all = read_proc_status()
    self_usage = resource.getrusage(resource.RUSAGE_SELF)
    result: dict[str, Any] = {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "host": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "cpu_count": os.cpu_count(),
            "machine": platform.machine(),
            "note": "WSL Ubuntu on Windows; desktop CPU, no audio device used (file-based WAV decode)",
        },
        "settings": {
            "max_clips": args.max_clips,
            "selected_clips": len(utterances),
            "snr_levels_db": snr_levels,
            "target_sr": TARGET_SR,
            "chunk_ms": CHUNK_MS,
            "noise_seed": args.seed,
            "noise_model": "synthetic stationary road noise (shaped Gaussian, 1/sqrt(f) tilt, 1.2 kHz low-pass, ~-20 dBFS); not real cabin recordings",
            "force_synth": bool(args.force_synth),
            "skip_tts": bool(args.skip_tts),
        },
        "models": {
            "stt": {
                "name": "vosk-model-small-en-us-0.15",
                "package": "vosk",
                "package_version": _package_version("vosk"),
                "license": "Apache-2.0",
                "path": str(VOSK_MODEL_DIR),
                "size_mb": round(_path_size_mb(VOSK_MODEL_DIR), 1),
            },
            "tts": {
                "runtime": f"piper {PIPER_RELEASE} (linux x86_64 release)",
                "runtime_license": "MIT (Piper); bundled espeak-ng is GPL-3.0",
                "voice": "en_US-lessac-medium",
                "voice_files": ["en_US-lessac-medium.onnx", "en_US-lessac-medium.onnx.json"],
                "voice_license": "Blizzard 2013 Lessac research licence (non-commercial; check before shipping)",
                "voice_dataset": "Blizzard 2013 Lessac",
                "path": str(PIPER_MODEL),
                "size_mb": round(_path_size_mb(PIPER_MODEL) + _path_size_mb(PIPER_MODEL.with_suffix(".onnx.json")), 1),
                "runtime_size_mb": round(_path_size_mb(PIPER_DIR), 1),
            },
        },
        "utterances": {
            "count": len(utterances),
            "scenario_count": sum(1 for u in utterances if u.source == "scenario"),
            "breadth_count": sum(1 for u in utterances if u.source == "breadth"),
            "negation_count": sum(1 for u in utterances if "negation" in u.tags),
            "sequence_count": sum(1 for u in utterances if u.expected_op == "find_sequence"),
            "ids": [u.id for u in utterances],
        },
        "tts": tts_summary,
        "tts_clips": tts_rows,
        "stt": {
            "model_load": model_info,
            "process_rss_after_all_mb": round(status_after_all.get("VmRSS", 0.0), 2) if status_after_all else None,
            "process_peak_rss_mb": round(status_after_all.get("VmHWM", 0.0), 2) if status_after_all else None,
            "process_cpu_s": round(self_usage.ru_utime + self_usage.ru_stime, 2),
            "conditions": conditions,
        },
        "parser_baseline": parser_baseline,
        "failures": {
            "count": len(failure_rows),
            "top": failure_rows[:25],
        },
    }
    return result


def _package_version(name: str) -> str | None:
    try:
        from importlib.metadata import version  # noqa: PLC0415

        return version(name)
    except Exception:  # noqa: BLE001
        return None


def print_summary(result: dict[str, Any]) -> None:
    print("\nVoice feasibility bench summary")
    print("=" * 108)
    print(f"Utterances: {result['utterances']['count']} "
          f"(scenarios {result['utterances']['scenario_count']}, "
          f"breadth {result['utterances']['breadth_count']}, "
          f"negation {result['utterances']['negation_count']}, "
          f"sequence {result['utterances']['sequence_count']})")
    tts = result["tts"]
    cold = tts.get("cold_cli", {})
    lat = cold.get("latency_ms", {})
    if tts.get("clips_synthesized"):
        print(f"TTS (Piper en_US-lessac-medium, cold CLI): "
              f"p50 {lat.get('p50')} ms, p95 {lat.get('p95')} ms, "
              f"RTF p50 {cold.get('rtf_p50')}, child peak RSS {tts.get('child_peak_rss_mb')} MB")
    elif tts.get("clips_cached_reused"):
        print(f"TTS: reused {tts['clips_cached_reused']} cached WAVs (use --force-synth to re-measure)")
    wb = tts.get("warm_batch", {})
    if wb.get("ok"):
        print(f"TTS (Piper one process, {wb['clips']} lines): "
              f"{wb['per_utterance_ms']} ms/utterance wall, {wb['cpu_ms_per_utterance']} ms/utt CPU, RTF {wb['rtf']}")
    load = result["stt"]["model_load"]
    print(f"STT model load: {load.get('load_ms')} ms, RSS after model {load.get('rss_after_model_mb')} MB "
          f"(peak {load.get('peak_rss_mb')} MB)")
    print("-" * 108)
    header = (
        f"{'condition':<12} {'clips':>5} {'WER':>7} {'meanWER':>8} {'p50 ms':>8} {'p95 ms':>8} "
        f"{'RTF':>6} {'opAcc':>6} {'catAcc':>7} {'fldAcc':>7} {'changed':>7}"
    )
    print(header)
    for cond_name, cond in result["stt"]["conditions"].items():
        s = cond["summary"]
        intent = s["intent"]
        def fmt_pct(v: float | None) -> str:
            return f"{v * 100:.1f}%" if v is not None else "n/a"
        print(
            f"{cond_name:<12} {s['clips']:>5} {fmt_pct(s['corpus_wer']):>7} "
            f"{fmt_pct(s['mean_clip_wer']):>8} {s['decode_ms']['p50']:>8.1f} {s['decode_ms']['p95']:>8.1f} "
            f"{s['rtf']['p50']:>6.3f} {fmt_pct(intent['op_accuracy']):>6} "
            f"{fmt_pct(intent['category_accuracy']):>7} {fmt_pct(intent['field_accuracy']):>7} "
            f"{intent['intent_changed_vs_original_parse']:>7}"
        )
    base = result["parser_baseline"]
    def pct(v: float | None) -> str:
        return f"{v * 100:.1f}%" if v is not None else "n/a"
    print("-" * 108)
    print(f"Rule parser on original text: op {pct(base['op_accuracy'])}, "
          f"category {pct(base['category_accuracy'])}, fields {pct(base['field_accuracy'])} "
          f"(clips {base['clips']}; parse p50 {base['rule_parse_ms']['p50']} ms)")
    print(f"Failures logged: {result['failures']['count']} (top {len(result['failures']['top'])} in JSON)")
    for row in result["failures"]["top"][:8]:
        print(f"  [{row['condition']}] {row['id']}: ref={row['text']!r} -> {row['transcript']!r} "
              f"(WER {row['wer']:.2f})")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Offline voice feasibility bench (Piper TTS + Vosk STT).")
    p.add_argument("--max-clips", type=int, default=DEFAULT_MAX_CLIPS, help="max utterances (default 50)")
    p.add_argument("--snr", type=float, nargs="*", default=list(DEFAULT_SNR_DB),
                   help="RMS-based SNR levels in dB for synthetic noise (default: 10 5); pass no values to skip noise")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED, help="noise mixing seed")
    p.add_argument("--force-synth", action="store_true", help="re-synthesize all WAVs with Piper")
    p.add_argument("--skip-tts", action="store_true", help="reuse cached WAVs, do not run Piper")
    p.add_argument("--out", default=str(ROOT / "docs" / "results" / "voice_bench.json"), help="JSON output path")
    p.add_argument("--self-check", action="store_true", help="only check model/binary presence and print setup")
    p.add_argument("--no-write", action="store_true", help="do not write JSON output")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.snr is not None and not args.snr and "--snr" in (argv or sys.argv):
        args.snr = []
    result = run_bench(args)
    if args.self_check:
        return 0
    if not args.no_write:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {out}")
    print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
