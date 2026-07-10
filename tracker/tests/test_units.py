"""Unit tests: robust fit outlier removal, association gating, GeoJSON output."""

from __future__ import annotations

from conftest import BASE, det, ll, sensor, T0

from tracker import TrackerConfig, fuse
from tracker.associate import _gate
from tracker.events import SensorEvent
from tracker.path import fit_path
from tracker.topology import SiteTopology


def _ev(sid, east, north, t_s):
    lat, lon = ll(east, north)
    ms = T0 + int(t_s * 1000)
    return SensorEvent(sensor_id=sid, lat=lat, lon=lon, t_peak=ms, t_start=ms,
                       t_end=ms, peak_score=0.9, n_hits=1, validator="specter",
                       det_ids=[f"{sid}-{ms}"])


def test_fit_drops_offline_outlier():
    events = [
        _ev("A", 2000, 0, 0.0),
        _ev("B", 1500, 0, 15.0),
        _ev("OFF", 1250, 800, 22.0),   # far off the line
        _ev("C", 1000, 0, 30.0),
        _ev("D", 500, 0, 45.0),
    ]
    fit = fit_path(events, TrackerConfig(fit_inlier_margin_m=200.0))
    assert [o.sensor_id for o in fit.outliers] == ["OFF"]
    assert len(fit.inliers) == 4
    assert fit.straightness > 0.95
    assert 30 < fit.speed_mps < 40


def test_gate_accepts_plausible_rejects_teleport():
    cfg = TrackerConfig()
    a = _ev("A", 0, 0, 0.0)
    ok = _ev("B", 750, 0, 20.0)      # 37.5 m/s
    fast = _ev("C", 5000, 0, 5.0)    # 1000 m/s
    same = _ev("A", 0, 0, 10.0)      # same sensor
    assert _gate(a, ok, cfg) is True
    assert _gate(a, fast, cfg) is False
    assert _gate(a, same, cfg) is False


def test_geojson_is_a_corridor_polygon_with_centerline():
    dets = [det("OUT-E", 2000, 0, 0.0), det("MID-E", 1250, 0, 20.0),
            det("IN-E", 500, 0, 40.0)]
    topo = SiteTopology.from_dict({"site": "B", "protected_lat": BASE[0],
        "protected_lon": BASE[1], "sensors": [
            sensor("OUT-E", 2000, 0, "outer", 0), sensor("MID-E", 1250, 0, "mid", 1),
            sensor("IN-E", 500, 0, "inner", 2)]})
    gj = fuse(dets, topo=topo, site="B")[0].to_geojson()
    assert gj["type"] == "Feature"
    assert gj["geometry"]["type"] == "Polygon"
    ring = gj["geometry"]["coordinates"][0]
    assert len(ring) >= 30 and ring[0] == ring[-1]      # closed ellipse ring
    lon, lat = ring[0]                                  # GeoJSON order is [lon, lat]
    assert -81 < lon < -80 and 28 < lat < 29
    center = gj["properties"]["centerline"]
    assert len(center) == 3                             # fitted best-guess path
    # the corridor must enclose every centerline vertex (it is the uncertainty
    # region around the path) — bounding-box check is sufficient for an ellipse
    lons = [c[0] for c in ring]; lats = [c[1] for c in ring]
    for clon, clat in center:
        assert min(lons) <= clon <= max(lons) and min(lats) <= clat <= max(lats)
    assert gj["properties"]["class"] == "owa"
    assert gj["properties"]["fences_crossed"] == 3
