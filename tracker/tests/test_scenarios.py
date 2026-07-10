"""End-to-end scenarios: the claims the tool has to make good on."""

from __future__ import annotations

from conftest import BASE, det, sensor

from tracker import TrackerConfig, fuse
from tracker.topology import SiteTopology


def _owa_topology():
    return SiteTopology.from_dict({
        "site": "TestBase",
        "protected_lat": BASE[0], "protected_lon": BASE[1],
        "sensors": [
            sensor("OUT-E", 2000, 0, fence_id="outer", ring_order=0),
            sensor("MID-E", 1250, 0, fence_id="mid", ring_order=1),
            sensor("IN-E", 500, 0, fence_id="inner", ring_order=2),
        ],
    })


def test_owa_inbound_crossing_confirms_and_classifies():
    # Straight inbound from the east at ~37.5 m/s across three fences.
    dets = [
        det("OUT-E", 2000, 0, 0.0),
        det("MID-E", 1250, 0, 20.0),
        det("IN-E", 500, 0, 40.0),
    ]
    tracks = fuse(dets, topo=_owa_topology(), site="TestBase")
    assert len(tracks) == 1
    t = tracks[0]
    assert t.cls == "owa"
    assert t.n_sensors == 3
    assert t.fences_crossed == 3
    assert 30 < t.speed_mps < 45
    assert t.features["straightness"] > 0.95


def test_car_winding_road_speed_classifies_car():
    # An L-shaped (turning) path at ~12 m/s; no protected point / fences.
    dets = [
        det("R1", 1500, 0, 0.0),
        det("R2", 1500, 800, 66.7),
        det("R3", 800, 800, 125.0),
    ]
    topo = SiteTopology.from_dict({"site": "Road", "sensors": [
        sensor("R1", 1500, 0), sensor("R2", 1500, 800), sensor("R3", 800, 800)]})
    tracks = fuse(dets, topo=topo, site="Road")
    assert len(tracks) == 1
    assert tracks[0].cls == "car"


def test_isolated_single_sensor_is_not_a_track():
    dets = [det("LONE", 1000, 0, 0.0), det("LONE", 1000, 0, 3.0)]  # one sensor, repeat hits
    tracks = fuse(dets, site="X")
    assert tracks == []


def test_teleport_false_positives_do_not_confirm():
    # Three hits whose pairwise implied speeds are all impossible (>70 m/s).
    dets = [
        det("A", 0, 0, 0.0),
        det("B", 5000, 0, 5.0),      # 1000 m/s
        det("C", 0, 5000, 10.0),     # ~700+ m/s
    ]
    tracks = fuse(dets, site="X")
    assert tracks == []


def test_stray_hit_inside_a_real_track_is_dropped():
    # Real straight inbound + one off-line stray at a plausible-ish time. With a
    # TIGHT fit margin the engine must still yield one OWA track with the stray
    # excluded. (At the km-scale DEFAULT margin the same stray is absorbed — a
    # hit 1.2 km off the line is consistent with acoustic range.)
    dets = [
        det("OUT-E", 2000, 0, 0.0),
        det("MID-E", 1250, 0, 20.0),
        det("IN-E", 500, 0, 40.0),
        det("STRAY", 1400, 1200, 25.0),   # far off the line
    ]
    cfg = TrackerConfig(fit_inlier_margin_m=200.0)
    tracks = fuse(dets, topo=_owa_topology(), cfg=cfg, site="TestBase")
    assert len(tracks) == 1
    t = tracks[0]
    assert t.cls == "owa"
    assert "STRAY" not in {m.split("-")[0] for m in t.members}
    assert t.n_sensors == 3
