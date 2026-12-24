"""Tests for the Milestone C multi-turn loop scenario test bed.

The loop itself does not exist yet. These tests validate the scenario schema
and execute the runnable-now subset through the existing DriveSimulator with a
fake straight-line router and deterministic in-memory stores, asserting zero
simulator violations and that every declared observable expectation holds.
Scenarios marked ``requires_loop`` are skipped explicitly and counted.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "loop_scenarios_script", ROOT / "scripts" / "10_loop_scenarios.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LOOP = _load_script()


@pytest.fixture(scope="module")
def scenarios():
    return LOOP.load_scenarios()


def test_scenario_file_is_valid_schema(scenarios):
    errors = LOOP.validate_scenarios(scenarios)
    assert errors == []
    assert 30 <= len(scenarios) <= 40
    ids = [s["id"] for s in scenarios]
    assert len(ids) == len(set(ids))
    for sc in scenarios:
        assert isinstance(sc["requires_loop"], bool)
        assert sc["note"].strip()
        assert sc["expect"]
        assert sc["steps"]


def test_every_coverage_category_is_present(scenarios):
    by_tag: dict[str, list[dict]] = {}
    for sc in scenarios:
        by_tag.setdefault(sc["tags"][0], []).append(sc)
    assert set(by_tag) == set(LOOP.ALLOWED_TAGS)
    for tag in LOOP.ALLOWED_TAGS:
        assert len(by_tag[tag]) >= 3, f"category {tag} has only {len(by_tag[tag])} scenarios"
    # Both runnable and loop-dependent expectations exist.
    assert any(not sc["requires_loop"] for sc in scenarios)
    assert any(sc["requires_loop"] for sc in scenarios)


def test_loop_requirements_are_explicitly_marked(scenarios):
    for sc in scenarios:
        loop_keys = LOOP._loop_keys_in(sc["expect"])
        if sc["requires_loop"]:
            assert loop_keys, f"{sc['id']} marked requires_loop without loop-only expectations"
            assert sc["note"].strip()
        else:
            assert not loop_keys, f"{sc['id']} is runnable but uses loop-only keys {loop_keys}"
        # Every turn-level expectation block is non-empty and observable.
        for block in sc["expect"].get("turns", []) or []:
            assert block
            assert all(k in LOOP.ALL_EXPECT_KEYS for k in block)


def test_runnable_scenarios_execute_with_zero_violations(scenarios, tmp_path):
    report = LOOP.build_report(scenarios, tmp_path)
    assert report["schema_errors"] == []
    assert report["total"] == len(scenarios)
    assert report["runnable"] == sum(1 for s in scenarios if not s["requires_loop"])
    assert report["requires_loop"] == sum(1 for s in scenarios if s["requires_loop"])
    assert report["runnable"] + report["requires_loop"] == report["total"]
    assert report["runnable"] >= 20

    for res in report["runnable_results"]:
        assert res["violations"] == [], f"{res['id']}: {res['violations']}"
        assert res["expectations_failed"] == [], f"{res['id']}: {res['expectations_failed']}"
        assert res["status"] == "passed", res["id"]
    assert report["runnable_passed"] == report["runnable"]
    assert report["runnable_failed"] == 0
    assert report["passed"] is True


def test_requires_loop_scenarios_are_skipped_with_reason(scenarios, tmp_path):
    report = LOOP.run_all(scenarios, tmp_path)
    expected_skipped = [s["id"] for s in scenarios if s["requires_loop"]]
    skipped = report["skipped_requires_loop"]
    assert [s["id"] for s in skipped] == expected_skipped
    assert report["requires_loop"] == len(expected_skipped)
    for item in skipped:
        assert item["reason"] == "requires Milestone C loop"
        assert item["note"].strip()
        assert item["category"] in LOOP.ALLOWED_TAGS
    # Skipped scenarios never appear in the runnable results.
    runnable_ids = {r["id"] for r in report["runnable_results"]}
    assert runnable_ids.isdisjoint(set(expected_skipped))


def test_category_counts_in_report(scenarios, tmp_path):
    report = LOOP.run_all(scenarios, tmp_path)
    by_cat = report["by_category"]
    assert set(by_cat) == set(LOOP.ALLOWED_TAGS)
    assert sum(v["total"] for v in by_cat.values()) == report["total"]
    assert sum(v["runnable"] for v in by_cat.values()) == report["runnable"]
    assert sum(v["requires_loop"] for v in by_cat.values()) == report["requires_loop"]
    for cat, counts in by_cat.items():
        assert counts["runnable"] + counts["requires_loop"] == counts["total"]
        assert counts["total"] >= 3, cat


def test_runnable_execution_is_deterministic(scenarios, tmp_path):
    r1 = LOOP.run_all(scenarios, tmp_path / "run1")
    r2 = LOOP.run_all(scenarios, tmp_path / "run2")
    sig1 = {r["id"]: r["signature"] for r in r1["runnable_results"]}
    sig2 = {r["id"]: r["signature"] for r in r2["runnable_results"]}
    assert sig1 == sig2
    for res1, res2 in zip(r1["runnable_results"], r2["runnable_results"]):
        assert res1["final_stops"] == res2["final_stops"]
        assert res1["final_pending_roles"] == res2["final_pending_roles"]
        assert res1["final_prefs"] == res2["final_prefs"]


def test_report_is_json_serializable(scenarios, tmp_path):
    report = LOOP.build_report(scenarios, tmp_path)
    text = json.dumps(report)
    round_trip = json.loads(text)
    assert round_trip["total"] == report["total"]
    assert round_trip["passed"] is report["passed"] is True
    assert len(round_trip["skipped_requires_loop"]) == report["requires_loop"]
