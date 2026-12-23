"""Thin platform-agnostic STT/TTS vertical slice and deterministic speech formatter.

The LLM handles *input* language only (utterance -> ``Query``). Output speech is
formatted deterministically from :class:`~roadtrip.models.PlanResult` so a tiny
model can never hallucinate an ETA, detour, or dietary claim when speaking back.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .models import Itinerary, PlanResult
from .parser import parse as rule_parse
from .parser_llm import HybridParseResult, LLMQueryParser
from .planner import RoadTripPlanner


@dataclass
class STTResult:
    text: str
    latency_ms: float = 0.0
    error: str | None = None


@dataclass
class TTSResult:
    text: str
    audio_bytes: bytes | None = None
    sample_rate: int | None = None
    latency_ms: float = 0.0
    error: str | None = None


class STTBackend(Protocol):
    name: str

    def transcribe(self, audio: bytes | str | Path, *, sample_rate: int = 16000) -> STTResult: ...


class TTSBackend(Protocol):
    name: str

    def synthesize(self, text: str) -> TTSResult: ...


class TextSTTBackend:
    """Zero-dep pass-through STT backend for desktop tests and scripted demos."""

    name = "text-passthrough"

    def transcribe(self, audio: bytes | str | Path, *, sample_rate: int = 16000) -> STTResult:
        t0 = time.perf_counter()
        if isinstance(audio, str):
            text = audio
        elif isinstance(audio, bytes):
            text = audio.decode("utf-8", errors="replace")
        else:
            text = Path(audio).read_text(encoding="utf-8")
        return STTResult(text=text.strip(), latency_ms=(time.perf_counter() - t0) * 1000.0)


class DryRunTTSBackend:
    """Zero-dep TTS backend that records spoken strings without audio hardware."""

    name = "dry-run-tts"

    def __init__(self) -> None:
        self.spoken: list[str] = []

    def synthesize(self, text: str) -> TTSResult:
        t0 = time.perf_counter()
        self.spoken.append(text)
        return TTSResult(text=text, audio_bytes=b"", latency_ms=(time.perf_counter() - t0) * 1000.0)


class VoskSTTBackend:
    """Optional offline STT wrapper for Vosk (~50 MB English model)."""

    def __init__(self, model_path: str | Path, *, name: str = "vosk"):
        self.model_path = Path(model_path)
        self.name = name
        self._model = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        try:
            from vosk import Model  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("vosk is not installed (optional offline STT dependency).") from exc
        if not self.model_path.exists():
            raise RuntimeError(f"Vosk model directory not found: {self.model_path}")
        self._model = Model(str(self.model_path))

    def transcribe(self, audio: bytes | str | Path, *, sample_rate: int = 16000) -> STTResult:
        t0 = time.perf_counter()
        try:
            self._ensure_loaded()
            from vosk import KaldiRecognizer  # type: ignore[import-not-found]

            pcm = Path(audio).read_bytes() if isinstance(audio, (str, Path)) else audio
            rec = KaldiRecognizer(self._model, sample_rate)
            rec.AcceptWaveform(pcm)
            payload = json.loads(rec.FinalResult())
            return STTResult(
                text=str(payload.get("text", "")).strip(),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001
            return STTResult(text="", latency_ms=(time.perf_counter() - t0) * 1000.0, error=str(exc))


class PiperTTSBackend:
    """Optional offline TTS wrapper calling the ``piper`` CLI (~60 MB voice)."""

    def __init__(self, model_path: str | Path, *, piper_bin: str = "piper", name: str = "piper"):
        self.model_path = Path(model_path)
        self.piper_bin = piper_bin
        self.name = name

    def synthesize(self, text: str) -> TTSResult:
        t0 = time.perf_counter()
        if not shutil.which(self.piper_bin):
            return TTSResult(
                text=text,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"piper binary not found: {self.piper_bin}",
            )
        if not self.model_path.exists():
            return TTSResult(
                text=text,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"Piper voice model not found: {self.model_path}",
            )
        try:
            proc = subprocess.run(
                [self.piper_bin, "--model", str(self.model_path), "--output_file", "-"],
                input=text.encode("utf-8"),
                capture_output=True,
                check=False,
                timeout=15.0,
            )
            if proc.returncode != 0:
                return TTSResult(
                    text=text,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    error=proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}",
                )
            return TTSResult(
                text=text,
                audio_bytes=proc.stdout,
                sample_rate=22050,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001
            return TTSResult(text=text, latency_ms=(time.perf_counter() - t0) * 1000.0, error=str(exc))


def format_spoken_response(result: PlanResult) -> str:
    """Format a concise, driver-safe spoken sentence deterministically from PlanResult."""
    if not result.ok:
        reason = result.infeasible_reason or ""
        if reason == "out_of_coverage":
            return (
                "That request goes outside your downloaded route pack. "
                "Download an expanded route pack while online, then try again."
            )
        if reason == "clarify":
            return "Sorry, I didn't catch that. What kind of stop do you need?"
        if reason == "verification_failed":
            return "I found a stop, but it failed the route or deadline check, so I left your plan unchanged."
        if reason == "deadline_infeasible":
            return "I can't reorder your stops to meet that deadline."
        if reason == "no_replaceable_stop":
            return "There is no upcoming stop to replace."
        if reason == "no_removable_stop":
            return "There is no upcoming stop to remove."
        if reason == "nothing_to_reorder":
            return "You need at least two stops to reorder."
        if reason == "too_many_stops":
            return "There are too many pending stops to reorder automatically."
        return "I couldn't find a stop that fits your constraints. Your plan is unchanged."

    if result.op == "set_preference":
        if not result.preferences_updated:
            return "I didn't recognize a preference to save."
        parts = [f"{k.replace('_', ' ')} to {v}" for k, v in result.preferences_updated.items()]
        return "Saved preference: " + ", ".join(parts) + "."

    if result.op == "remove_stop":
        eta = result.verification.arrival_clock if result.verification and result.verification.arrival_clock else None
        return f"Removed the next stop. New ETA {eta}." if eta else "Removed the next stop."

    if result.op == "reorder_stops":
        eta = result.verification.arrival_clock if result.verification and result.verification.arrival_clock else None
        return f"Reordered your stops. New ETA {eta}." if eta else "Reordered your stops."

    if result.op == "find_sequence" and result.selected:
        names = " then ".join(c.poi.name for c in result.selected)
        eta = result.verification.arrival_clock if result.verification and result.verification.arrival_clock else None
        suffix = f" New ETA {eta}." if eta else ""
        return f"Added {names}.{suffix}"

    if result.selected:
        cand = result.selected[0]
        bits = [f"Next stop: {cand.poi.name}"]
        if cand.poi.exit_ref:
            bits.append(f"exit {cand.poi.exit_ref}")
        if cand.detour_min is not None:
            bits.append(f"{cand.detour_min:.1f} minutes extra")
        if cand.arrival_clock:
            bits.append(f"arrive {cand.arrival_clock}")
        notes: list[str] = []
        if "vegetarian_likely_unverified" in cand.flags:
            notes.append("vegetarian option is unverified")
        if "hours_missing" in cand.flags or "hours_unparsed" in cand.flags:
            notes.append("hours are unverified")
        text = ", ".join(bits) + "."
        if notes:
            text += " Note: " + " and ".join(notes) + "."
        if result.verification and result.verification.arrival_clock:
            text += f" New ETA {result.verification.arrival_clock}."
        return text

    return result.message


@dataclass
class VoiceTurnResult:
    transcript: str
    parse_result: HybridParseResult
    plan_result: PlanResult
    spoken_text: str
    tts_result: TTSResult
    timings_ms: dict[str, float] = field(default_factory=dict)


class VoiceFrontEnd:
    """Composes STT -> Query parser -> deterministic planner -> template TTS."""

    def __init__(
        self,
        planner: RoadTripPlanner,
        *,
        stt: STTBackend | None = None,
        tts: TTSBackend | None = None,
        parser: LLMQueryParser | None = None,
    ):
        self.planner = planner
        self.stt = stt or TextSTTBackend()
        self.tts = tts or DryRunTTSBackend()
        self.parser = parser

    def handle_turn(
        self,
        itinerary: Itinerary,
        audio_or_text: bytes | str | Path,
        *,
        apply: bool = True,
    ) -> VoiceTurnResult:
        t_start = time.perf_counter()
        stt_res = self.stt.transcribe(audio_or_text)
        t_parse = time.perf_counter()
        if self.parser is not None:
            parse_res = self.parser.parse(stt_res.text)
        else:
            parse_res = HybridParseResult(query=rule_parse(stt_res.text), source="rule")
        parse_ms = (time.perf_counter() - t_parse) * 1000.0

        t_plan = time.perf_counter()
        plan_res = self.planner.execute(itinerary, parse_res.query, apply=apply)
        plan_ms = (time.perf_counter() - t_plan) * 1000.0

        spoken = format_spoken_response(plan_res)
        tts_res = self.tts.synthesize(spoken)
        total_ms = (time.perf_counter() - t_start) * 1000.0
        return VoiceTurnResult(
            transcript=stt_res.text,
            parse_result=parse_res,
            plan_result=plan_res,
            spoken_text=spoken,
            tts_result=tts_res,
            timings_ms={
                "stt_ms": stt_res.latency_ms,
                "parse_ms": parse_ms,
                "plan_ms": plan_ms,
                "tts_ms": tts_res.latency_ms,
                "total_ms": total_ms,
            },
        )
