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


def test_quad_ring_track_classifies_quad_not_owa_or_car():
    # Patrick regression (2026-07-16): quad-ring tracks were mislabeled owa/car
    # by the fixed-wing discriminator. A slow, near-hovering quad must read as
    # "quad" — never "Shahed at 1 m/s" (owa) nor "car".
    dets = [
        det("Q-A", 0, 0, 0.0, ring="quad", validator="ganon-v6p"),
        det("Q-B", 120, 30, 12.0, ring="quad", validator="ganon-v6p"),
        det("Q-C", 200, -20, 26.0, ring="quad", validator="ganon-v6p"),
    ]
    tracks = fuse(dets, site="Patrick")
    assert len(tracks) == 1
    assert tracks[0].cls == "quad"
    assert tracks[0].features["ring"] == "quad"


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
    # Quad ring (300 m radius): 5 km in 5 s is a genuine teleport. (Under the
    # OWA 10 km radius those circles overlap enough for one slow object, so the
    # teleport test is inherently a tight-radius scenario.)
    dets = [
        det("A", 0, 0, 0.0, ring="quad"),
        det("B", 5000, 0, 5.0, ring="quad"),      # 1000 m/s
        det("C", 0, 5000, 10.0, ring="quad"),     # ~700+ m/s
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
