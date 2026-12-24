"""Offline unit tests for pure helpers in scripts/09_voice_bench.py.

No Vosk/Piper models or audio hardware required; tests cover WER math,
token/number normalization, RMS noise mixing, resampling, WAV I/O, and the
deterministic utterance selection from the repo's data files.
"""

from __future__ import annotations

import importlib.util
import math
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "09_voice_bench.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("voice_bench_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["voice_bench_script"] = module
    spec.loader.exec_module(module)
    return module


vb = _load_module()


def test_normalize_tokens_handles_punctuation_case_and_numbers():
    assert vb.normalize_tokens("Find me gas before 2 pm!") == [
        "find", "me", "gas", "before", "two", "pm",
    ]
    assert vb.normalize_tokens("twenty minutes") == ["twenty", "minutes"]
    assert vb.normalize_tokens("20 minutes") == ["twenty", "minutes"]
    assert vb.normalize_tokens("I-5 at exit 257") == ["i", "five", "at", "exit", "two", "hundred", "fifty", "seven"]
    assert vb.normalize_tokens("0.5 minutes") == ["zero", "point", "five", "minutes"]
    assert vb.normalize_tokens("Don't stop") == ["dont", "stop"]


def test_edit_distance_and_word_error_rate_basics():
    assert vb.edit_distance([], []) == 0
    assert vb.edit_distance(["a", "b"], []) == 2
    assert vb.edit_distance([], ["a", "b", "c"]) == 3
    assert vb.edit_distance(list("kitten"), list("sitting")) == 3
    assert vb.word_error_rate("find gas", "find gas") == 0.0
    assert vb.word_error_rate("find gas", "find guess") == 0.5
    assert vb.word_error_rate("find gas now", "find gas") == pytest_approx(1 / 3)
    assert vb.word_error_rate("find gas", "find gas now") == pytest_approx(0.5)
    assert vb.word_error_rate("find gas", "") == 1.0
    assert vb.word_error_rate("", "") == 0.0
    assert vb.word_error_rate("find gas", "find gas now later") == 1.0
    # Number formatting differences should not count as errors.
    assert vb.word_error_rate("Find gas in 20 minutes", "find gas in twenty minutes") == 0.0


def pytest_approx(value: float):
    import pytest

    return pytest.approx(value)


def test_word_counts_classify_sub_deletion_insertion():
    assert vb.word_counts("find gas", "find guess") == (1, 0, 0)
    assert vb.word_counts("find gas now", "find gas") == (0, 1, 0)
    assert vb.word_counts("find gas", "find gas now") == (0, 0, 1)
    assert vb.word_counts("a b c", "a x c") == (1, 0, 0)
    subs, dels, ins = vb.word_counts("find a gas station", "find gas station")
    assert (subs, dels, ins) == (0, 1, 0)


def test_percentile_monotonic():
    vals = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert vb.percentile(vals, 50) == 30.0
    assert vb.percentile(vals, 95) == 50.0
    assert vb.percentile(vals, 0) == 10.0
    assert vb.percentile([], 50) is None
    assert vb.percentile([7.0], 95) == 7.0


def test_mix_at_snr_scales_noise_power_correctly():
    rng = np.random.default_rng(1)
    t = np.arange(16000)
    signal = (3000 * np.sin(2 * math.pi * 440 * t / 16000)).astype(np.int16)
    noise = (rng.standard_normal(16000) * 1000).astype(np.int16)
    for snr_db in (20.0, 10.0, 5.0):
        mixed = vb.mix_at_snr(signal, noise, snr_db)
        assert mixed.dtype == np.int16
        assert mixed.shape == signal.shape
        noise_component = mixed.astype(np.float64) - signal.astype(np.float64)
        # Clipping is negligible at these levels; measured SNR should be close.
        measured = 20 * math.log10(vb.rms(signal) / vb.rms(noise_component))
        assert abs(measured - snr_db) < 0.3


def test_mix_at_snr_edge_cases_and_clipping():
    assert vb.mix_at_snr(np.zeros(0, dtype=np.int16), np.zeros(0, dtype=np.int16), 10.0).size == 0
    silent = np.zeros(10, dtype=np.int16)
    noise = np.ones(10, dtype=np.int16) * 100
    assert np.array_equal(vb.mix_at_snr(silent, noise, 10.0), silent)
    try:
        vb.mix_at_snr(np.ones(10, dtype=np.int16), np.zeros(10, dtype=np.int16), 10.0)
    except ValueError:
        pass
    else:
        raise AssertionError("zero-RMS noise should raise ValueError")
    loud = np.full(4, 32767, dtype=np.int16)
    mixed = vb.mix_at_snr(loud, np.full(4, 32767, dtype=np.int16), 4.0)
    assert int(mixed.max()) <= 32767 and int(mixed.min()) >= -32768
    assert np.all(mixed == 32767)


def test_generate_highway_noise_is_deterministic_and_finite():
    a = vb.generate_highway_noise(8000, 16000, seed=42)
    b = vb.generate_highway_noise(8000, 16000, seed=42)
    c = vb.generate_highway_noise(8000, 16000, seed=43)
    assert a.dtype == np.int16 and a.shape == (8000,)
    assert np.array_equal(a, b)
    assert not np.array_equal(a, c)
    assert 500 < vb.rms(a) < 6000  # ~ -20 dBFS target (3277 RMS)
    assert vb.generate_highway_noise(0, 16000).size == 0
    assert vb.generate_highway_noise(3, 16000, seed=1).shape == (3,)


def test_resample_linear_rate_change_and_identity():
    same = np.arange(-100, 100, dtype=np.int16)
    assert np.array_equal(vb.resample_linear(same, 16000, 16000), same)
    up = vb.resample_linear(same, 8000, 16000)
    assert len(up) == 400
    down = vb.resample_linear(same, 22050, 16000)
    assert len(down) == round(200 * 16000 / 22050)
    const = np.full(100, 1234, dtype=np.int16)
    out = vb.resample_linear(const, 22050, 16000)
    assert np.all(out == 1234)
    assert vb.resample_linear(np.zeros(0, dtype=np.int16), 22050, 16000).size == 0


def test_wav_roundtrip(tmp_path):
    samples = np.array([0, 100, -100, 32767, -32768], dtype=np.int16)
    path = tmp_path / "clip.wav"
    vb.write_wav(path, samples, 16000)
    loaded, rate = vb.read_wav(path)
    assert rate == 16000
    assert np.array_equal(loaded, samples)
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == 16000


def test_select_utterances_deterministic_and_covers_parser_suite():
    a = vb.select_utterances(max_clips=50)
    b = vb.select_utterances(max_clips=50)
    assert [u.id for u in a] == [u.id for u in b]
    assert 40 <= len(a) <= 60
    assert len({u.id for u in a}) == len(a)
    assert len({vb._text_key(u.text) for u in a}) == len(a)
    texts = " ".join(u.text.lower() for u in a)
    for needle in ("gas", "eat", "coffee", "restroom", "20 minutes", "5 minutes off the highway"):
        assert needle in texts, needle
    assert any("negation" in u.tags for u in a)
    assert any(u.expected_op == "find_sequence" for u in a)
    assert any(u.source == "scenario" for u in a)
    assert any("vegetarian" in u.text.lower() for u in a)
    # Does not mutate the source text.
    assert all(u.text for u in a)


def test_field_matches_nullable_requirement_semantics():
    assert vb._field_matches("require_restroom", None, None)
    assert vb._field_matches("require_restroom", None, False)
    assert not vb._field_matches("require_restroom", None, True)
    assert vb._field_matches("lookahead_min", 20.0, 20.0)
    assert not vb._field_matches("lookahead_min", 20.0, 15.0)
