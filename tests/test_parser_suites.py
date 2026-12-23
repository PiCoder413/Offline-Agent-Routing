"""Tests for the Phase 2 parser evaluation suites, manifest, and bench script."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import fields as dataclass_fields
from pathlib import Path

from roadtrip.models import CATEGORIES, Query
from roadtrip.parser_bench import load_eval_suite, load_scenario_cases
from roadtrip.tool_schema import ALLOWED_OPS, ALLOWED_PREFERENCE_KEYS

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
