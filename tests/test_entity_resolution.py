"""Offline tests for deterministic Overture -> OSM entity resolution."""

from __future__ import annotations

import pytest

from roadtrip.routepack import (
    MATCH_MIN_SCORE,
    match_overture_to_osm,
    normalize_phone,
    normalize_website,
    score_match,
)


def _osm(
    place_id: str = "osm:node/1",
    name: str = "Place",
    category: str | None = "restaurant",
    lat: float = 35.95,
    lon: float = -120.0,
    **kw,
) -> dict:
    base = {
        "place_id": place_id, "name": name, "brand": None,
        "category": category, "website": None, "phone": None,
        "lat": lat, "lon": lon,
    }
    base.update(kw)
    return base


def _ov(
    id: str = "ov-1",
    name: str = "Place",
    taxonomy: str | None = "restaurant",
    lat: float = 35.9502,
    lon: float = -120.0,
    **kw,
) -> dict:
    base = {
        "id": id, "name": name, "brand": None, "taxonomy": taxonomy,
        "category": taxonomy, "confidence": 0.9, "operating_status": "open",
        "websites": [], "phone": None, "lat": lat, "lon": lon,
        "sources": [{"license": "CDLA-Permissive-2.0"}],
    }
    base.update(kw)
    return base


def test_exact_name_and_category_match():
    ov = _ov("ov1", "Taco Shack", "restaurant", lat=35.9503)
    osm = _osm("osm:node/1", "Taco Shack", "restaurant")
    matched, unmatched = match_overture_to_osm([ov], [osm])
    assert matched == {0: "osm:node/1"}
    assert unmatched == []

    # The same name well outside the radius does not match.
    far = _ov("ov2", "Taco Shack", "restaurant", lat=35.96)
    matched, unmatched = match_overture_to_osm([far], [osm])
    assert matched == {} and unmatched == [0]
    matched, _ = match_overture_to_osm([far], [osm], radius_m=1500.0)
    assert matched == {0: "osm:node/1"}


def test_brand_match_and_compatible_category_group():
    # Overture name differs, but the shared brand and food-family category match.
    ov = _ov("ov1", "McDonald's of Buttonwillow", "fast_food_restaurant",
             lat=35.9502, brand="McDonald's")
    osm = _osm("osm:node/1", "McDonald's", "fast_food", brand="McDonald's")
    matched, unmatched = match_overture_to_osm([ov], [osm])
    assert matched == {0: "osm:node/1"} and unmatched == []

    # restaurant vs cafe (coffee_shop) are in the same food group: lower score, accepted.
    ov2 = _ov("ov2", "Route Diner", "coffee_shop")
    osm2 = _osm("osm:node/2", "Route Diner", "restaurant")
    scored = score_match(ov2, osm2)
    assert scored is not None and scored[0] >= MATCH_MIN_SCORE
    assert match_overture_to_osm([ov2], [osm2])[0] == {0: "osm:node/2"}

    # Unknown category does not block a name match.
    ov3 = _ov("ov3", "Mystery Stop", None)
    osm3 = _osm("osm:node/3", "Mystery Stop", "cafe")
    assert match_overture_to_osm([ov3], [osm3])[0] == {0: "osm:node/3"}
    # ...and a missing OSM category also still matches by name.
    ov4 = _ov("ov4", "Mystery Stop", "cafe")
    osm4 = _osm("osm:node/4", "Mystery Stop", None)
    assert match_overture_to_osm([ov4], [osm4])[0] == {0: "osm:node/4"}


def test_incompatible_category_rejected_even_with_name_or_phone():
    # Same company name and phone, but a restaurant record must not fuse with
    # the gas-station record at the same truck stop.
    osm = _osm("osm:node/1", "Love's", "restaurant", phone="(555) 123-4567")
    ov = _ov("ov1", "Love's", "gas_station", lat=35.9501, phone="+1 555 123 4567")
    assert score_match(ov, osm) is None
    matched, unmatched = match_overture_to_osm([ov], [osm])
    assert matched == {} and unmatched == [0]


def test_phone_match_handles_formatting_and_different_names():
    osm = _osm("osm:node/1", "Bob's Diner", "restaurant", phone="(555) 123-4567")
    ov = _ov("ov1", "Bob's Family Restaurant", "restaurant", lat=35.9504,
             phone="+1 555 123 4567")
    assert normalize_phone("+1 (555) 123-4567") == "5551234567"
    assert normalize_phone("555.123.4567") == "5551234567"
    assert normalize_phone("123") == ""
    scored = score_match(ov, osm)
    assert scored is not None and scored[0] >= MATCH_MIN_SCORE
    assert match_overture_to_osm([ov], [osm])[0] == {0: "osm:node/1"}

    # Too far away -> blocked by proximity even with matching phone.
    far = _ov("ov2", "Bob's Family Restaurant", "restaurant", lat=35.952,
              phone="+1 555 123 4567")
    assert match_overture_to_osm([far], [osm])[0] == {}


def test_website_match_and_generic_websites_ignored():
    osm = _osm("osm:node/1", "Road Cafe", "cafe", website="https://www.roadcafe.example/menu")
    ov = _ov("ov1", "Roadside Espresso", "cafe", lat=35.9503,
             websites=["http://roadcafe.example/"])
    assert normalize_website("https://www.RoadCafe.example/menu") == "roadcafe.example"
    assert normalize_website("https://www.facebook.com/roadcafe") == ""
    assert match_overture_to_osm([ov], [osm])[0] == {0: "osm:node/1"}

    # A shared generic social-media page is not an identity signal.
    osm_g = _osm("osm:node/2", "Place A", "restaurant",
                 website="https://www.facebook.com/placea")
    ov_g = _ov("ov2", "Place B", "restaurant", lat=35.9502,
               websites=["https://facebook.com/placeb"])
    assert match_overture_to_osm([ov_g], [osm_g]) == ({}, [0])


def test_one_to_one_greedy_and_determinism():
    osm_places = [
        _osm("osm:node/1", "Shell", "fuel", lat=35.95),
        _osm("osm:node/2", "Shell", "fuel", lat=35.9505),
    ]
    overture_rows = [
        _ov("ov1", "Shell", "gas_station", lat=35.9501),
        _ov("ov2", "Shell", "gas_station", lat=35.9504),
    ]
    matched, unmatched = match_overture_to_osm(overture_rows, osm_places)
    assert matched == {0: "osm:node/1", 1: "osm:node/2"}
    assert unmatched == []

    # Three Overture records competing for two OSM places: only two match.
    extra = _ov("ov3", "Shell", "gas_station", lat=35.9502)
    matched2, unmatched2 = match_overture_to_osm(overture_rows + [extra], osm_places)
    assert len(matched2) == 2 and len(unmatched2) == 1
    assert len(set(matched2.values())) == 2  # 1-1: no OSM place reused
    # Deterministic across runs.
    assert match_overture_to_osm(overture_rows + [extra], osm_places) == (matched2, unmatched2)


def test_threshold_overrides_and_no_signal_pairs():
    osm = _osm("osm:node/1", "Solo Cafe", "cafe", lat=35.95, lon=-120.0)
    # Same name but far -> score_match None (distance filter).
    ov_far = _ov("ov1", "Solo Cafe", "cafe", lat=35.951, lon=-120.0)
    assert score_match(ov_far, osm, radius_m=50.0) is None
    # Name-only match has a finite score; raising min_score excludes it.
    ov = _ov("ov2", "Solo Cafe", "cafe", lat=35.9502, lon=-120.0)
    assert match_overture_to_osm([ov], [osm], min_score=10.0) == ({}, [0])
    # No shared signal at the same location -> never a candidate.
    unrelated = _ov("ov3", "Different Name", "cafe", lat=35.9502, lon=-120.0)
    assert score_match(unrelated, osm) is None
    assert match_overture_to_osm([unrelated], [osm]) == ({}, [0])
