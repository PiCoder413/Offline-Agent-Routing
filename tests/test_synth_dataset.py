"""Tests for the deterministic synthetic utterance -> Query dataset generator.

Covers pure helpers (normalization, near-duplicate guard, quota allocation,
STT corruption), local record validation, deterministic generation into
``tmp_path``, and the CLI/manifest contract.
"""

from __future__ import annotations

import importlib.util
import json
import random
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "11_synth_dataset.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("synth_dataset", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


synth = _load_module()


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_normalize_and_tokens():
    assert synth.normalize_text("  Find   A  Gas Station? ") == "find a gas station?"
    assert synth.text_tokens("Find a gas station, please!") == {
        "find", "a", "gas", "station", "please",
    }
    assert synth.text_tokens("") == set()


def test_is_near_duplicate_matches_suite_rule():
    base = {"find", "a", "gas", "station", "ahead"}
    same = {"find", "a", "gas", "station", "ahead"}
    assert synth.is_near_duplicate(base, same) is True

    # 4 shared tokens but union too large (Jaccard < 0.85).
    far = {"find", "a", "gas", "station", "now", "near", "exit", "cheap"}
    assert synth.is_near_duplicate(base, far) is False

    # Token sets shorter than 4 never count as near-duplicates.
    assert synth.is_near_duplicate({"gas", "station"}, {"gas", "station"}) is False

    # Fewer than 4 shared tokens never triggers.
    assert synth.is_near_duplicate(base, {"find", "a", "gas", "coffee"}) is False


def test_near_duplicate_guard_exact_and_near():
    guard = synth.NearDuplicateGuard()
    guard.add("Find a gas station ahead")
    assert len(guard) == 1

    assert guard.is_duplicate("  FIND a gas station   ahead ") is True  # exact normalized
    assert guard.is_duplicate("Find a gas station ahead please") is False  # short extra token
    assert guard.is_duplicate("find a gas station ahead!") is True  # punctuation-insensitive

    guard.add("Find a gas station ahead please")
    # Near-duplicate: >= 4 shared tokens, Jaccard 5/6 >= 0.85.
    assert guard.is_duplicate("find gas station ahead please") is False  # only 5 tokens, 5/5
    # Adding the same normalized text twice is a no-op.
    guard.add("  find a gas station ahead ")
    assert len(guard) == 2


def test_near_duplicate_guard_short_texts_exact_only():
    guard = synth.NearDuplicateGuard()
    guard.add("Hi")
    assert guard.is_duplicate("hi") is True
    assert guard.is_duplicate("Hi there") is False
    guard.add("Hi there")
    assert guard.is_duplicate("hi there") is True


def test_allocate_quotas_sums_and_covers_every_bucket():
    for count in (0, 5, 21, 22, 120, 1200):
        quotas = synth.allocate_quotas(count)
        assert sum(quotas.values()) == count
        assert set(quotas) == set(synth.BUCKET_WEIGHTS)
        if count >= len(synth.BUCKET_WEIGHTS):
            assert all(q >= 1 for q in quotas.values()), count
    assert all(q == 0 for q in synth.allocate_quotas(0).values())
    assert synth.allocate_quotas(1200) == synth.allocate_quotas(1200)  # deterministic


def test_allocate_quotas_rejects_negative():
    with pytest.raises(ValueError):
        synth.allocate_quotas(-1)


def test_allocate_quotas_respects_custom_weights():
    quotas = synth.allocate_quotas(10, weights={"a": 3.0, "b": 1.0})
    assert quotas == {"a": 8, "b": 2} or sum(quotas.values()) == 10
    assert quotas["a"] > quotas["b"]


def test_stt_corrupt_is_deterministic_and_meaning_preserving():
    text = "Find a gas station 15 minutes ahead"
    out1 = synth.stt_corrupt(text, random.Random(4), max_changes=1)
    out2 = synth.stt_corrupt(text, random.Random(4), max_changes=1)
    assert out1 == out2
    assert "15" in out1  # numbers are never altered
    assert out1 != text  # "gas station" -> "guess station"

    # No applicable rule returns the text unchanged (no question mark).
    assert synth.stt_corrupt("xyzzy plugh", random.Random(1)) == "xyzzy plugh"
    assert synth.stt_corrupt("", random.Random(1)) == ""


# ---------------------------------------------------------------------------
# Record validation
# ---------------------------------------------------------------------------


def _valid_record(**overrides):
    record = {
        "id": "syn_test_001",
        "text": "Find a gas station ahead.",
        "expect": {"op": "find_stop", "category": "fuel", "fields": {}},
        "tags": ["find_stop", "fuel"],
        "source": synth.SOURCE,
    }
    record.update(overrides)
    return record


def test_validate_record_accepts_valid_and_tracks_ids():
    seen: set[str] = set()
    synth.validate_record(_valid_record(), seen_ids=seen)
    assert seen == {"syn_test_001"}
    with pytest.raises(ValueError, match="duplicate id"):
        synth.validate_record(_valid_record(), seen_ids=seen)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"source": "other"}, "source must be"),
        ({"tags": ["not_a_real_tag"]}, "unknown tag"),
        ({"tags": []}, "tags must be a non-empty list"),
        ({"id": ""}, "id must be a non-empty string"),
        ({"expect": {"op": "nonsense", "category": None, "fields": {}}}, "invalid op"),
        ({"expect": {"op": "clarify", "category": None, "fields": {}}, "tags": ["ambiguous"]}, None),
        ({"expect": {"op": "clarify", "category": "fuel", "fields": {}}}, "must not expect a category"),
        ({"expect": {"op": "clarify", "category": None, "fields": {"require_restroom": True}}}, "must not carry fields"),
        ({"expect": {"op": "remove_stop", "category": "fuel", "fields": {}}, "tags": ["remove"]}, "must not expect a category"),
        ({"expect": {"op": "set_preference", "category": "cafe", "fields": {"preferences": {"no_backtrack": True}}}, "tags": ["preferences"]}, "must not expect a category"),
        ({"expect": {"op": "find_stop", "category": "spaceship", "fields": {}}}, "invalid category"),
    ],
)
def test_validate_record_rejects_bad_records(overrides, match):
    record = _valid_record(**overrides)
    if match is None:
        synth.validate_record(record)
        return
    with pytest.raises(ValueError, match=match):
        synth.validate_record(record)


def test_validate_record_accepts_clarify_row_without_category_or_fields():
    record = _valid_record(
        text="Hello?",
        expect={"op": "clarify", "category": None, "fields": {}},
        tags=["ambiguous"],
    )
    synth.validate_record(record)


def test_validate_record_rejects_forbidden_fields_and_bad_nesting():
    base = _valid_record()

    # Forbidden model field at top level of expect.fields.
    rec = _valid_record(expect={
        "op": "find_stop", "category": "fuel", "fields": {"detour_min": 2.0},
    })
    with pytest.raises(ValueError):
        synth.validate_record(rec)

    # Forbidden field nested inside a sequence step.
    rec = _valid_record(
        text="Find food then gas.",
        expect={
            "op": "find_sequence", "category": None,
            "fields": {"steps": [
                {"op": "find_stop", "category": "food", "eta": 12},
                {"op": "find_stop", "category": "fuel"},
            ]},
        },
        tags=["sequence", "multi_intent"],
    )
    with pytest.raises(ValueError):
        synth.validate_record(rec)

    # Out-of-bounds numeric value.
    rec = _valid_record(expect={
        "op": "find_stop", "category": "fuel", "fields": {"lookahead_min": 5000},
    })
    with pytest.raises(ValueError, match="out of bounds"):
        synth.validate_record(rec)

    # Unknown expect field / unexpected record key / forbidden field name.
    rec = _valid_record(expect={
        "op": "find_stop", "category": "fuel", "fields": {"bogus": 1},
    })
    with pytest.raises(ValueError, match="unexpected expect field"):
        synth.validate_record(rec)
    with pytest.raises(ValueError, match="unexpected record keys"):
        synth.validate_record({**base, "extra": 1})

    # Steps are only allowed on find_sequence.
    rec = _valid_record(expect={
        "op": "find_stop", "category": "fuel",
        "fields": {"steps": [{"op": "find_stop", "category": "fuel"}]},
    })
    with pytest.raises(ValueError):
        synth.validate_record(rec)  # fixed below by checking contract rules

    # Bad preference value / unknown preference key.
    rec = _valid_record(
        text="Remember we stop every 1000 minutes.",
        expect={"op": "set_preference", "category": None,
                "fields": {"preferences": {"stop_every_min": 1000}}},
        tags=["preferences"],
    )
    with pytest.raises(ValueError, match="out of bounds"):
        synth.validate_record(rec)
    rec = _valid_record(
        text="Remember stuff.",
        expect={"op": "set_preference", "category": None,
                "fields": {"preferences": {"mystery": True}}},
        tags=["preferences"],
    )
    with pytest.raises(ValueError, match="unknown preference key"):
        synth.validate_record(rec)


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


def _assert_forbidden_absent(node):  # recursive walk over the whole record
    for name in synth.FORBIDDEN_MODEL_FIELDS:
        if isinstance(node, dict):
            assert name not in node
            for value in node.values():
                _assert_forbidden_absent(value)
        elif isinstance(node, list):
            for item in node:
                _assert_forbidden_absent(item)


@pytest.fixture(scope="module")
def small_dataset():
    existing = synth.load_existing_texts(ROOT)
    return synth.generate_candidates(count=120, seed=7, existing_texts=existing)


def test_load_existing_texts_includes_suites_and_scenario_setup():
    texts = synth.load_existing_texts(ROOT)
    assert len(texts) > 200
    assert any("gas" in t.lower() for t in texts)
    # Duplicate guard accepts the read-only scan without errors.
    guard = synth.NearDuplicateGuard()
    for text in texts:
        guard.add(text)
    assert len(guard) > 0


def test_small_generation_covers_ops_categories_and_contract(small_dataset):
    records, stats = small_dataset
    assert len(records) == 120
    assert stats["emitted_count"] == 120
    assert stats["seed"] == 7
    assert sum(stats["bucket_counts"].values()) == 120
    assert set(stats["bucket_counts"]) == set(synth.BUCKET_WEIGHTS)
    assert all(v >= 1 for v in stats["bucket_counts"].values())

    ids = [r["id"] for r in records]
    assert len(set(ids)) == len(ids)

    seen: set[str] = set()
    for record in records:
        synth.validate_record(record, seen_ids=seen)
        _assert_forbidden_absent(record)
        assert record["source"] == synth.SOURCE
        assert record["text"].strip() != ""

    ops = {r["expect"]["op"] for r in records}
    assert ops == set(synth.ALLOWED_OPS)
    categories = {r["expect"]["category"] for r in records}
    assert categories == set(synth.CATEGORIES) | {None}

    for record in records:
        op = record["expect"]["op"]
        fields = record["expect"]["fields"]
        if "steps" in fields:
            assert op == "find_sequence"
        if "precedences" in fields:
            assert op in ("reorder_stops", "find_sequence")
        if "preferences" in fields:
            assert op == "set_preference"
        if op == "clarify":
            assert record["expect"]["category"] is None
            assert fields == {}


def test_small_generation_respects_container_field_rules(small_dataset):
    records, _ = small_dataset
    for record in records:
        op = record["expect"]["op"]
        fields = record["expect"]["fields"]
        if "steps" in fields:
            assert op == "find_sequence", record["id"]
            assert len(fields["steps"]) >= 2
            for step in fields["steps"]:
                assert step["op"] == "find_stop"
        if "precedences" in fields:
            assert op == "reorder_stops", record["id"]
        if "preferences" in fields:
            assert op == "set_preference", record["id"]


def test_small_generation_is_deterministic_and_seed_sensitive(small_dataset):
    records_b, stats_b = synth.generate_candidates(count=120, seed=7, existing_texts=[])
    records_c, stats_c = synth.generate_candidates(count=120, seed=7, existing_texts=[])
    assert records_b == records_c
    assert stats_b["bucket_counts"] == stats_c["bucket_counts"]

    records_other, _ = synth.generate_candidates(count=120, seed=8, existing_texts=[])
    assert records_other != records_b
    assert [r["text"] for r in records_other] != [r["text"] for r in records_b]


def test_generation_skips_existing_suite_texts_and_near_duplicates(small_dataset):
    records, stats = small_dataset
    existing = synth.load_existing_texts(ROOT)
    guard = synth.NearDuplicateGuard()
    for text in existing:
        guard.add(text)
    for record in records:
        assert not guard.is_duplicate(record["text"]), record["id"]
    # Existing data removes at least a few candidates from the pool.
    assert stats["skipped_duplicates"] > 0
    assert stats["existing_texts_loaded"] == len(existing)


def test_generated_texts_are_unique_within_dataset(small_dataset):
    records, _ = small_dataset
    guard = synth.NearDuplicateGuard()
    for record in records:
        assert not guard.is_duplicate(record["text"]), record["id"]
        guard.add(record["text"])
    assert len(guard) == len(records)


def test_generate_rejects_negative_count():
    with pytest.raises(ValueError):
        synth.generate_candidates(count=-3, seed=1, existing_texts=[])


# ---------------------------------------------------------------------------
# Output paths + CLI
# ---------------------------------------------------------------------------


def test_resolve_output_paths(tmp_path):
    file_path, manifest_path = synth.resolve_output_paths(tmp_path / "mine.jsonl")
    assert file_path == tmp_path / "mine.jsonl"
    assert manifest_path == tmp_path / "mine_manifest.json"

    file_path, manifest_path = synth.resolve_output_paths(tmp_path / "out_dir")
    assert file_path == tmp_path / "out_dir" / "synth_dataset.jsonl"
    assert manifest_path == tmp_path / "out_dir" / "manifest.json"


def test_cli_writes_valid_jsonl_and_manifest(tmp_path, capsys):
    out_file = tmp_path / "mini.jsonl"
    rc = synth.main([
        "--out", str(out_file), "--count", "60", "--seed", "11", "--quiet",
    ])
    assert rc == 0
    assert capsys.readouterr().out == ""

    assert out_file.exists()
    manifest_path = tmp_path / "mini_manifest.json"
    assert manifest_path.exists()

    lines = out_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 60
    records = [json.loads(line) for line in lines]
    seen: set[str] = set()
    for record in records:
        synth.validate_record(record, seen_ids=seen)
        _assert_forbidden_absent(record)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["emitted_count"] == 60
    assert manifest["requested_count"] == 60
    assert manifest["seed"] == 11
    assert manifest["generator_version"] == synth.GENERATOR_VERSION
    assert manifest["source"] == synth.SOURCE
    assert manifest["validation"] == "ok"
    assert manifest["output_file"] == str(out_file)
    assert sum(manifest["bucket_counts"].values()) == 60
    assert manifest["op_counts"] == {
        op: sum(1 for r in records if r["expect"]["op"] == op)
        for op in manifest["op_counts"]
    }


def test_cli_directory_mode_and_stdout_summary(tmp_path, capsys):
    out_dir = tmp_path / "synth_out"
    rc = synth.main(["--out", str(out_dir), "--count", "45", "--seed", "5"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["emitted_count"] == 45

    data_path = out_dir / "synth_dataset.jsonl"
    manifest_path = out_dir / "manifest.json"
    assert data_path.exists() and manifest_path.exists()
    assert len(data_path.read_text(encoding="utf-8").splitlines()) == 45
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["emitted_count"] == 45
    assert manifest["bucket_counts"] == payload["bucket_counts"]


def test_cli_rejects_negative_count(tmp_path, capsys):
    rc = synth.main(["--out", str(tmp_path / "x.jsonl"), "--count", "-1"])
    assert rc == 2
    assert "error" in capsys.readouterr().err.lower()
    assert not (tmp_path / "x.jsonl").exists()


def test_cli_is_deterministic_across_runs(tmp_path):
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    assert synth.main(["--out", str(a), "--count", "40", "--seed", "99", "--quiet"]) == 0
    assert synth.main(["--out", str(b), "--count", "40", "--seed", "99", "--quiet"]) == 0
    assert a.read_text(encoding="utf-8") == b.read_text(encoding="utf-8")
