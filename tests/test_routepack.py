"""Offline tests for the route-pack provenance/confidence prototype."""

import pytest

from roadtrip import routepack
from roadtrip.geo import Polyline
from roadtrip.models import Poi

ROUTE = Polyline([(36.0, -120.0), (35.9, -120.0)])


def _poi(**kw):
    base = dict(
        key=None, id="osm:node/1", source="osm", name="Place", category="restaurant",
        lat=35.95, lon=-120.0, opening_hours=None, vegetarian=None, vegan=None,
        restroom=None, brand=None, exit_osm_id=None, exit_ref=None,
        updated_at="2026-01-01T00:00:00Z", tags={},
    )
    base.update(kw)
    return Poi(**base)


def _ov(**kw):
    base = dict(
        id="ov-1", name="Place", brand=None, taxonomy="restaurant", category="restaurant",
        confidence=0.9, operating_status="open",
        websites=["https://example.com/menu"], phone="+1 555 0100",
        lat=35.95, lon=-120.0,
        sources=[{"license": "CDLA-Permissive-2.0", "provider": "overture"}],
    )
    base.update(kw)
    return base


def test_osm_explicit_tags_and_overture_fusion():
    conn = routepack.connect()
    poi = _poi(
        id="osm:node/1", name="Veg Diner", lat=35.95, lon=-120.0001,
        vegetarian=True, restroom=True, opening_hours="Mo-Su 08:00-20:00",
        tags={"diet:vegetarian": "yes", "toilets": "yes"},
    )
    place_id = routepack.add_osm_place(conn, poi, ROUTE)
    assert place_id == "osm:node/1"

    ov = _ov(id="ov-1", name="Veg Diner", taxonomy="vegetarian_restaurant",
             category="vegetarian_restaurant", lat=35.9502, lon=-120.0002)
    osm_rows = [{"place_id": place_id, "name": "Veg Diner", "brand": None,
                 "lat": poi.lat, "lon": poi.lon}]
    matched, unmatched = routepack.match_overture_to_osm([ov], osm_rows, radius_m=100.0)
    assert matched == {0: place_id}
    assert unmatched == []
    routepack.add_overture_source(conn, place_id, ov, release="2026-12-16.0")

    # Sources stay separate with their own licences.
    sources = conn.execute(
        "SELECT source, license FROM place_sources WHERE place_id=? ORDER BY source", (place_id,)
    ).fetchall()
    assert [(r["source"], r["license"]) for r in sources] == [
        ("osm", "ODbL-1.0"),
        ("overture", "CDLA-Permissive-2.0"),
    ]

    # Explicit OSM tag wins over Overture category inference.
    veg = routepack.get_attribute(conn, place_id, "vegetarian")
    assert veg["confidence"] == "verified" and veg["value"] == "yes" and veg["source"] == "osm"
    status = routepack.vegetarian_status(conn, place_id)
    assert status["verified"] is True
    assert status["likely"] is True
    assert status["best"]["confidence"] == "verified"

    # Overture-only fields are 'reported', OSM hours are 'verified'.
    site = routepack.get_attribute(conn, place_id, "website")
    assert site["confidence"] == "reported" and site["source"] == "overture"
    assert routepack.get_attribute(conn, place_id, "opening_hours")["confidence"] == "verified"
    assert routepack.get_attribute(conn, place_id, "restroom")["value"] == "yes"

    stats = routepack.pack_stats(conn)
    assert stats["places"] == 1
    assert stats["multi_source_places"] == 1
    assert stats["source_records"] == {"osm": 1, "overture": 1}
    assert stats["vegetarian_verified_places"] == 1
    assert stats["opening_hours_verified_places"] == 1

    # Route projection was recorded.
    row = conn.execute("SELECT along_km, offset_km FROM places WHERE place_id=?", (place_id,)).fetchone()
    assert row["along_km"] == pytest.approx(5.56, abs=0.2)
    assert row["offset_km"] < 0.05


def test_overture_only_vegan_place_is_likely_not_verified():
    conn = routepack.connect()
    ov = _ov(id="ov-2", name="Green Bowl", taxonomy="vegan_restaurant",
             category="vegan_restaurant", lat=35.94, lon=-120.0)
    exits = [{"osm_id": 42, "ref": "42", "lat": 35.941, "lon": -120.0}]
    place_id = routepack.add_overture_only_place(
        conn, ov, ROUTE, release="2026-12-16.0", exits=exits
    )
    assert place_id == "overture:ov-2"
    status = routepack.vegetarian_status(conn, place_id)
    assert status["verified"] is False          # hard require_vegetarian must reject
    assert status["likely"] is True             # soft prefer_vegetarian may surface it
    assert status["best"]["confidence"] == "likely"
    assert status["best"]["method"] == "category_inference"
    assert routepack.get_attribute(conn, place_id, "vegan")["confidence"] == "likely"
    row = conn.execute("SELECT category, exit_osm_id, exit_ref FROM places WHERE place_id=?", (place_id,)).fetchone()
    assert row["category"] == "restaurant"
    assert row["exit_osm_id"] == 42 and row["exit_ref"] == "42"


def test_explicit_no_tag_is_verified_no_and_not_affirmative():
    conn = routepack.connect()
    poi = _poi(id="osm:node/2", name="Steakhouse", vegetarian=False,
               tags={"diet:vegetarian": "no"})
    place_id = routepack.add_osm_place(conn, poi, ROUTE)
    attr = routepack.get_attribute(conn, place_id, "vegetarian")
    assert attr["confidence"] == "verified" and attr["value"] == "no"
    status = routepack.vegetarian_status(conn, place_id)
    assert status["verified"] is False and status["likely"] is False


def test_cuisine_inference_is_likely_only():
    conn = routepack.connect()
    poi = _poi(id="osm:node/3", name="Juice Spot", category="cafe", tags={"cuisine": "juice"})
    place_id = routepack.add_osm_place(conn, poi, ROUTE)
    status = routepack.vegetarian_status(conn, place_id)
    assert status["verified"] is False
    assert status["likely"] is True
    assert status["best"]["method"] == "cuisine_inference"
    assert routepack.pack_stats(conn)["vegetarian_likely_only_places"] == 1


def test_overture_category_without_dietary_signal_stays_unknown():
    conn = routepack.connect()
    ov = _ov(id="ov-3", name="Burger Barn", taxonomy="fast_food_restaurant",
             category="fast_food_restaurant")
    place_id = routepack.add_overture_only_place(conn, ov, ROUTE, release="2026-12-16.0")
    status = routepack.vegetarian_status(conn, place_id)
    assert status == {"verified": False, "likely": False, "best": None, "attributes": []}
    assert routepack.get_attribute(conn, place_id, "opening_hours") is None
    assert routepack.pack_stats(conn)["vegetarian_verified_places"] == 0


def test_overture_category_mapping_and_name_normalization():
    assert routepack.map_overture_category("fast_food_restaurant") == "fast_food"
    assert routepack.map_overture_category("restaurant") == "restaurant"
    assert routepack.map_overture_category("mexican_restaurant") == "restaurant"
    assert routepack.map_overture_category("vegetarian_restaurant") == "restaurant"
    assert routepack.map_overture_category("coffee_shop") == "cafe"
    assert routepack.map_overture_category("gas_station") == "fuel"
    assert routepack.map_overture_category("convenience_store") == "convenience"
    assert routepack.map_overture_category("public_restroom") == "restroom"
    assert routepack.map_overture_category("rest_stop") == "rest_area"
    assert routepack.map_overture_category("bakery") is None
    assert routepack.normalize_name("McDonald's #123") == "mcdonalds123"


def test_overture_multiple_source_licenses_are_preserved():
    conn = routepack.connect()
    ov = _ov(
        id="ov-4", name="Mixed Place", lat=35.96, lon=-120.0,
        sources=[
            {"license": "CDLA-Permissive-2.0", "provider": "meta"},
            {"license": "Apache-2.0", "provider": "foursquare"},
            {"license": "CDLA-Permissive-2.0", "provider": "overture"},
        ],
    )
    place_id = routepack.add_overture_only_place(conn, ov, ROUTE, release="2026-12-16.0")
    row = conn.execute("SELECT license FROM place_sources WHERE place_id=?", (place_id,)).fetchone()
    assert row["license"] == "CDLA-Permissive-2.0; Apache-2.0"
