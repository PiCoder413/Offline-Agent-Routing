"""Tests for the Phase 2 parser evaluation suites, manifest, and bench script."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import fields as dataclass_fields
from pathlib import Path

from roadtrip.models import CATEGORIES, Query
from roadtrip.parser_bench import (
    load_eval_suite,
    load_scenario_cases,
    normalize_category_for_scoring,
)
from roadtrip.tool_schema import (
    ALLOWED_OPS,
    ALLOWED_PREFERENCE_KEYS,
    NUMERIC_BOUNDS,
    PREFERENCE_BOUNDS,
    _CONTAINER_FIELDS_BY_OP,
    query_gbnf,
    validate_query_payload,
)

ROOT = Path(__file__).resolve().parents[1]


def test_breadth_suite_is_well_formed():
    cases = load_eval_suite(ROOT / "data" / "parser_breadth.json")
    assert len(cases) >= 60
    ids = [c.id for c in cases]
    assert len(ids) == len(set(ids))
    q_fields = {f.name for f in dataclass_fields(Query)}
    for c in cases:
        assert c.expected_op in ALLOWED_OPS, c.id
        if c.expected_category is not None:
            assert c.expected_category in CATEGORIES, c.id
        for key in c.check_fields:
            assert key in q_fields, (c.id, key)
        if "preferences" in c.check_fields:
            for pk in c.check_fields["preferences"]:
                assert pk in ALLOWED_PREFERENCE_KEYS, (c.id, pk)
    tags = {t for c in cases for t in c.tags}
    assert {"negation", "llm_rescue", "rule_silent_miss"} <= tags


def test_adversarial_suite_is_well_formed():
    cases = load_eval_suite(ROOT / "data" / "parser_adversarial.json")
    assert len(cases) >= 20
    assert len({c.id for c in cases}) == len(cases)
    for c in cases:
        assert c.expected_op in ALLOWED_OPS, c.id
        if c.expected_category is not None:
            assert c.expected_category in CATEGORIES, c.id


def test_model_manifest_is_valid_json_and_marks_gated_models():
    manifest = json.loads((ROOT / "data" / "model_manifest.json").read_text(encoding="utf-8"))
    models = {m["id"]: m for m in manifest["models"]}
    assert models["qwen2.5-0.5b-instruct-q4_k_m"]["gated"] is False
    assert models["qwen3-0.6b-q4_k_m"]["gated"] is False
    assert models["functiongemma-270m-q4_k_m"]["gated"] is True
    assert models["functiongemma-270m-q4_k_m"]["status"] == "queued_gated"
    for m in manifest["models"]:
        assert m["license"]
        assert m["file"].endswith(".gguf")


def test_rule_baseline_script_runs_offline(tmp_path):
    out = tmp_path / "report.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "06_parser_bench.py"),
         "--mode", "rule", "--suite", "all", "--out", str(out)],
        capture_output=True, text=True, check=False, cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["mode"] == "rule"
    assert report["summary"]["schema_valid_rate"] == 1.0
    assert report["summary"]["op_accuracy"] >= 0.85


def test_scenarios_suite_still_loads():
    cases = load_scenario_cases()
    assert len(cases) == 19


def test_eval_suites_respect_op_specific_container_fields():
    """Container fields in the labelled suites stay within the hardened contract."""
    allowed_ops = {
        field: {op for op, fields in _CONTAINER_FIELDS_BY_OP.items() if field in fields}
        for field in ("precedences", "preferences", "steps")
    }
    paths = (
        ROOT / "data" / "parser_breadth.json",
        ROOT / "data" / "parser_adversarial.json",
        ROOT / "data" / "parser_suite_large_dev.json",
        ROOT / "data" / "parser_suite_large_heldout.json",
    )
    for path in paths:
        for case in load_eval_suite(path):
            ops = set(case.op_any or (case.expected_op,))
            for field in ("precedences", "preferences", "steps"):
                if field in case.check_fields and case.check_fields[field]:
                    assert ops & allowed_ops[field], (path.name, case.id, field, ops)
    # And the op-restricted grammar exposes the same container fields.
    for op in ALLOWED_OPS:
        gbnf = query_gbnf(op=op)
        for field in ("precedences", "preferences", "steps"):
            present = f'\\"{field}\\"' in gbnf
            assert present == (op in allowed_ops[field]), (op, field, present)


def test_category_normalization_is_scoring_helper_only():
    assert normalize_category_for_scoring("cafe", "food") == "food"
    assert normalize_category_for_scoring("cafe", "cafe") == "cafe"
    # Validator itself stays strict (no normalization of category values).
    q, errs = validate_query_payload({"op": "find_stop", "category": "food"})
    assert errs == [] and q is not None and q.category == "food"
    q2, errs2 = validate_query_payload({"op": "find_stop", "category": "bogus"})
    assert q2 is None and "invalid_category:bogus" in errs2


# ---------------------------------------------------------------------------
# Large labelled evaluation suites (data/parser_suite_large_{dev,heldout}.json)
# ---------------------------------------------------------------------------

TAG_VOCABULARY = {
    # existing tags
    "ambiguous", "bounds", "case", "contradiction", "coverage",
    "forbidden_field_guard", "injection", "llm_rescue", "malformed",
    "multi_intent", "negation", "nonsense", "rule_silent_miss", "unicode",
    "unknown_category", "unknown_op",
    # bucket tags
    "find_stop", "fuel", "food", "cafe", "charging", "convenience",
    "restroom", "rest_area", "parking", "water", "lookahead", "detour",
    "deadline", "duration", "alternatives", "staffed", "backtrack",
    "soft_vegetarian", "hard_vegetarian", "preferences", "replace",
    "remove", "reorder", "sequence", "stt_corruption",
}

CHECKABLE_FIELDS = {
    "lookahead_min", "max_detour_min", "no_backtrack", "require_restroom",
    "require_vegetarian", "prefer_vegetarian", "min_alternatives",
    "prefer_cluster", "prefer_staffed", "stop_duration_min", "arrive_by_min",
    "precedences", "preferences", "steps",
}

DEV_BUCKETS = {
    "fuel": 26, "food": 28, "cafe": 16, "charging": 12, "convenience": 12,
    "restroom": 18, "rest_area": 22, "parking": 8, "water": 8,
    "mod": 120, "pref": 40, "replace": 24, "remove": 22, "reorder": 28,
    "seq": 36, "neg": 50, "clar": 60, "adv": 70,
}
HELDOUT_BUCKETS = {
    "fuel": 7, "food": 7, "cafe": 4, "charging": 3, "convenience": 3,
    "restroom": 4, "rest_area": 6, "parking": 2, "water": 2,
    "mod": 30, "pref": 10, "replace": 6, "remove": 6, "reorder": 7,
    "seq": 9, "neg": 12, "clar": 15, "adv": 17,
}


def _suite_bucket(case_id: str) -> str:
    parts = case_id.split("_")
    return "_".join(parts[1:-1])


def _validate_expect_fields(expect_fields: dict, cid: str, *, step: bool = False) -> None:
    for key, val in expect_fields.items():
        assert key in CHECKABLE_FIELDS, (cid, key)
        if step:
            assert key not in ("precedences", "preferences", "steps"), (cid, key)
        if key in NUMERIC_BOUNDS:
            lo, hi = NUMERIC_BOUNDS[key]
            assert isinstance(val, (int, float)) and not isinstance(val, bool), (cid, key)
            assert lo <= float(val) <= hi, (cid, key, val)
            if key in ("arrive_by_min", "min_alternatives"):
                assert isinstance(val, int), (cid, key)
        elif key in ("require_restroom", "require_vegetarian"):
            assert val is None or isinstance(val, bool), (cid, key, val)
        elif key in ("no_backtrack", "prefer_vegetarian", "prefer_cluster", "prefer_staffed"):
            assert isinstance(val, bool), (cid, key, val)
        elif key == "preferences":
            assert isinstance(val, dict) and val, (cid, key)
            for pk, pv in val.items():
                assert pk in ALLOWED_PREFERENCE_KEYS, (cid, pk)
                if pk in ("no_backtrack", "prefer_cluster"):
                    assert isinstance(pv, bool), (cid, pk, pv)
                elif pk == "stop_every_min":
                    lo, hi = PREFERENCE_BOUNDS[pk]
                    assert isinstance(pv, int) and lo <= pv <= hi, (cid, pk, pv)
                else:
                    lo, hi = PREFERENCE_BOUNDS[pk]
                    assert isinstance(pv, (int, float)) and not isinstance(pv, bool), (cid, pk)
                    assert lo <= float(pv) <= hi, (cid, pk, pv)
        elif key == "precedences":
            assert isinstance(val, list) and 1 <= len(val) <= 4, (cid, key)
            for pair in val:
                assert isinstance(pair, list) and len(pair) == 2, (cid, key, pair)
                assert pair[0] in CATEGORIES and pair[1] in CATEGORIES, (cid, key, pair)
        elif key == "steps":
            assert isinstance(val, list) and 1 <= len(val) <= 6, (cid, key)
            for s in val:
                assert isinstance(s, dict), (cid, key, s)
                assert s.get("op", "find_stop") == "find_stop", (cid, s)
                assert set(s) <= (CHECKABLE_FIELDS - {"precedences", "preferences", "steps", "op"}) | {"op", "category"}, (cid, s)
                if "category" in s and s["category"] is not None:
                    assert s["category"] in CATEGORIES, (cid, s)
                _validate_expect_fields({k: v for k, v in s.items() if k not in ("op", "category")}, cid, step=True)
        else:
            raise AssertionError(f"unhandled field {key} in {cid}")


def _validate_large_suite(path: Path, *, prefix: str, expected_buckets: dict[str, int]) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) == sum(expected_buckets.values()), path.name
    ids: list[str] = []
    texts: list[str] = []
    for item in raw:
        assert set(item) <= {"id", "text", "expect", "tags", "note"}, item.get("id")
        cid = item["id"]
        assert re.fullmatch(rf"{prefix}_[a-z_]+_\d{{3}}", cid), cid
        assert isinstance(item["text"], str), cid
        tags = item.get("tags", [])
        assert isinstance(tags, list) and tags, cid
        for tag in tags:
            assert tag in TAG_VOCABULARY, (cid, tag)
            assert re.fullmatch(r"[a-z_]+", tag), (cid, tag)
        expect = item["expect"]
        assert isinstance(expect, dict), cid
        assert "op" in expect or "op_any" in expect, cid
        assert "op" not in expect or expect["op"] in ALLOWED_OPS, (cid, expect.get("op"))
        if "op_any" in expect:
            assert isinstance(expect["op_any"], list) and expect["op_any"], cid
            assert all(op in ALLOWED_OPS for op in expect["op_any"]), cid
        if "category" in expect and expect["category"] is not None:
            assert expect["category"] in CATEGORIES, (cid, expect["category"])
        if "category_any" in expect:
            assert expect["category_any"] and all(c in CATEGORIES for c in expect["category_any"]), cid
        _validate_expect_fields(dict(expect.get("fields") or {}), cid)
        ids.append(cid)
        texts.append(item["text"])
    assert len(ids) == len(set(ids)), "duplicate ids"
    counts = Counter(_suite_bucket(cid) for cid in ids)
    assert dict(counts) == expected_buckets, (path.name, dict(counts))
    return raw


def test_large_suites_schema_and_buckets():
    paths = {
        "dev": (ROOT / "data" / "parser_suite_large_dev.json", "lg", DEV_BUCKETS),
        "heldout": (ROOT / "data" / "parser_suite_large_heldout.json", "lh", HELDOUT_BUCKETS),
    }
    raw_by_split = {}
    for split, (path, prefix, buckets) in paths.items():
        raw_by_split[split] = _validate_large_suite(path, prefix=prefix, expected_buckets=buckets)

    # Texts must be unique within and across the two files, and disjoint from the
    # existing 127-case suites.
    def norm(text: str) -> str:
        return re.sub(r"\s+", " ", text.strip().lower())

    dev_texts = {norm(item["text"]) for item in raw_by_split["dev"]}
    held_texts = {norm(item["text"]) for item in raw_by_split["heldout"]}
    assert len(dev_texts) == 600
    assert len(held_texts) == 150
    assert dev_texts.isdisjoint(held_texts)

    existing_texts: set[str] = set()
    for name in ("parser_breadth.json", "parser_adversarial.json", "scenarios.json"):
        for item in json.loads((ROOT / "data" / name).read_text(encoding="utf-8")):
            if item.get("text"):
                existing_texts.add(norm(item["text"]))
            for setup in item.get("setup", []) or []:
                existing_texts.add(norm(setup))
    assert (dev_texts | held_texts).isdisjoint(existing_texts)

    # Near-duplicate guard: no pair with >=4 shared vocabulary tokens and
    # Jaccard similarity >= 0.85.
    def tokens(text: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", norm(text)))

    all_items = raw_by_split["dev"] + raw_by_split["heldout"]
    tok_sets = [(item["id"], tokens(item["text"])) for item in all_items]
    for i in range(len(tok_sets)):
        id_a, ta = tok_sets[i]
        if len(ta) < 4:
            continue
        for j in range(i + 1, len(tok_sets)):
            id_b, tb = tok_sets[j]
            if len(tb) < 4:
                continue
            inter = ta & tb
            if len(inter) >= 4 and len(inter) / len(ta | tb) >= 0.85:
                raise AssertionError(f"near-duplicate texts: {id_a} vs {id_b}")


def test_large_suites_load_and_bench_harness_wiring(tmp_path):
    dev_cases = load_eval_suite(ROOT / "data" / "parser_suite_large_dev.json")
    held_cases = load_eval_suite(ROOT / "data" / "parser_suite_large_heldout.json")
    assert len(dev_cases) == 600
    assert len(held_cases) == 150
    assert {c.id for c in dev_cases}.isdisjoint({c.id for c in held_cases})
    # Negative-field expectation semantics still hold for the new rows.
    neg = [c for c in dev_cases if c.id == "lg_neg_001"][0]
    assert neg.check_fields == {"require_restroom": None}

    out = tmp_path / "large_heldout.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "06_parser_bench.py"),
         "--mode", "rule", "--suite", "large_heldout", "--out", str(out)],
        capture_output=True, text=True, check=False, cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["suite"] == "large_heldout"
    assert report["summary"]["cases"] == 150
    assert report["summary"]["schema_valid_rate"] == 1.0
