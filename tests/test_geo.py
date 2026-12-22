import pytest

from roadtrip.geo import Polyline, bbox_expand_km, decode_polyline, haversine_km


def test_haversine_sf_to_la():
    sf = (37.7749, -122.4194)
    la = (34.0522, -118.2437)
    assert haversine_km(sf, la) == pytest.approx(559.0, abs=3.0)


def test_haversine_zero_and_symmetry():
    a, b = (36.0, -120.0), (35.9, -119.8)
    assert haversine_km(a, a) == pytest.approx(0.0, abs=1e-9)
    assert haversine_km(a, b) == pytest.approx(haversine_km(b, a), rel=1e-12)


def test_polyline_projection_along_and_offset():
    line = Polyline([(36.0, -120.0), (35.9, -120.0), (35.8, -120.0)])
    assert line.total_km == pytest.approx(22.24, abs=0.05)

    # 35.9 is the midpoint of the 36.0 -> 35.8 line (the shared shape point)
    proj = line.project(35.9, -120.0)
    assert proj.along_km == pytest.approx(line.total_km / 2, abs=0.05)
    assert proj.offset_km == pytest.approx(0.0, abs=1e-6)

    # 35.95 is the midpoint of the first segment (a quarter of the way along)
    first_seg = line.project(35.95, -120.0)
    assert first_seg.along_km == pytest.approx(line.total_km / 4, abs=0.05)

    # 0.01 deg west of the line at lat 35.9 -> ~0.905 km offset
    off = line.project(35.9, -120.01)
    assert off.along_km == pytest.approx(line.total_km / 2, abs=0.05)
    assert off.offset_km == pytest.approx(0.905, abs=0.02)


def test_projection_beyond_ends_clamps():
    line = Polyline([(36.0, -120.0), (35.9, -120.0)])
    behind = line.project(36.05, -120.0)
    assert behind.along_km == pytest.approx(0.0, abs=1e-6)
    assert behind.offset_km == pytest.approx(5.56, abs=0.1)

    beyond = line.project(35.8, -120.0)
    assert beyond.along_km == pytest.approx(line.total_km, abs=1e-6)


@pytest.mark.parametrize("km", [0.0, 1.0, 5.5, 12.3, None])
def test_point_at_km_roundtrip(km):
    line = Polyline([(36.0, -120.0), (35.95, -119.98), (35.9, -120.0), (35.8, -119.95)])
    target = line.total_km if km is None else km
    pt = line.point_at_km(target)
    proj = line.project(*pt)
    assert proj.along_km == pytest.approx(target, abs=0.05)
    assert proj.offset_km == pytest.approx(0.0, abs=0.01)


def test_slice_and_bbox_between():
    line = Polyline([(36.0, -120.0), (35.9, -120.0), (35.8, -120.0)])
    sub = line.slice(2.0, 6.0)
    assert len(sub) >= 2
    first, last = line.project(*sub[0]), line.project(*sub[-1])
    assert first.along_km == pytest.approx(2.0, abs=0.05)
    assert last.along_km == pytest.approx(6.0, abs=0.05)
    min_lat, min_lon, max_lat, max_lon = line.bbox_between(2.0, 6.0)
    assert max_lat == pytest.approx(36.0, abs=0.02)
    assert min_lat == pytest.approx(35.946, abs=0.01)


def test_bbox_expand_km():
    bbox = bbox_expand_km((35.0, -120.0, 36.0, -119.0), 5.0)
    assert bbox[0] == pytest.approx(35.0 - 5.0 / 110.574, abs=1e-6)
    assert bbox[2] == pytest.approx(36.0 + 5.0 / 110.574, abs=1e-6)
    assert bbox[1] < -120.0 and bbox[3] > -119.0


def test_decode_polyline_precision5():
    # canonical example from Google's encoded polyline documentation
    pts = decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@", precision=5)
    assert pts[0] == pytest.approx((38.5, -120.2), abs=1e-4)
    assert pts[1] == pytest.approx((40.7, -120.95), abs=1e-4)
    assert pts[2] == pytest.approx((43.252, -126.453), abs=1e-4)
