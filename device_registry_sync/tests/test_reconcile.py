"""Reconcile planner: create / track / curated-preserve / locked / sim-skip /
never-null-on-empty / source-default-curated."""

from device_registry_sync.reconcile import plan_upserts


def test_creates_new_device_with_full_shape():
    hb = {"devNew": {"lat": "28.5", "lon": "-80.6", "site": "north", "origin": "device"}}
    out = plan_upserts(hb, {}, now_ms=10)
    assert len(out) == 1
    d = out[0]
    assert d["id"] == "devNew" and d["device_id"] == "devNew"
    assert (d["lat"], d["lon"]) == (28.5, -80.6)
    assert d["site"] == "north" and d["origin"] == "device"
    assert d["source"] == "heartbeat" and d["status"] == "active"
    # shape parity with the seed builder (status/device_type/alt present)
    assert d["device_type"] is None and d["alt"] is None
    assert d["registered_at"] == 10 and d["updated_at"] == 10


def test_sim_origin_is_skipped():
    hb = {
        "DRONE-SENSOR-001": {"lat": "1.0", "lon": "2.0", "site": "x", "origin": "sim"},
        "ARGOS-SH003": {"lat": "3.0", "lon": "4.0", "site": "Shaw", "origin": "argos"},
    }
    out = plan_upserts(hb, {}, now_ms=1)
    assert [d["device_id"] for d in out] == ["ARGOS-SH003"]  # sim never registered


def test_heartbeat_managed_updates_only_on_change():
    existing = {"devA": {"id": "devA", "device_id": "devA", "lat": 1.0, "lon": 2.0,
                         "site": "S", "origin": "device", "source": "heartbeat"}}
    same = {"devA": {"lat": "1.0", "lon": "2.0", "site": "S", "origin": "device"}}
    assert plan_upserts(same, existing, now_ms=1) == []
    moved = {"devA": {"lat": "3.0", "lon": "4.0", "site": "S", "origin": "device"}}
    out = plan_upserts(moved, existing, now_ms=99)
    assert len(out) == 1 and (out[0]["lat"], out[0]["lon"]) == (3.0, 4.0)
    assert out[0]["updated_at"] == 99


def test_coordless_burst_does_not_null_known_coords():
    # The latest burst had no GPS (writer stamps "") — must NOT wipe stored coords.
    existing = {"devA": {"device_id": "devA", "lat": 28.5, "lon": -80.6,
                         "site": "S", "origin": "device", "source": "heartbeat"}}
    hb = {"devA": {"lat": "", "lon": "", "site": "S", "origin": "device"}}
    assert plan_upserts(hb, existing, now_ms=1) == []


def test_curated_doc_with_coords_not_overwritten():
    hb = {"devA": {"lat": "1.0", "lon": "2.0", "site": "live", "origin": "argos"}}
    existing = {"devA": {"device_id": "devA", "lat": 28.5, "lon": -80.6,
                         "site": "Patrick", "origin": "argos", "source": "shaw_roster"}}
    assert plan_upserts(hb, existing, now_ms=1) == []


def test_curated_doc_gets_only_empty_fields_filled():
    hb = {"PHONE-X": {"lat": "5.0", "lon": "6.0", "site": "live", "origin": "live"}}
    existing = {"PHONE-X": {"device_id": "PHONE-X", "lat": None, "lon": None,
                            "site": "Patrick", "origin": "device", "source": "ingest_device_map"}}
    out = plan_upserts(hb, existing, now_ms=7)
    assert len(out) == 1
    d = out[0]
    assert (d["lat"], d["lon"]) == (5.0, 6.0)  # filled
    assert d["site"] == "Patrick" and d["origin"] == "device"  # curated preserved


def test_sourceless_doc_treated_as_curated():
    # A doc without `source` (e.g. a future enrollment writer) must be preserved,
    # not classified as heartbeat-managed and overwritten.
    hb = {"devA": {"lat": "9.0", "lon": "9.0", "site": "live", "origin": "device"}}
    existing = {"devA": {"device_id": "devA", "lat": 1.0, "lon": 2.0,
                         "site": "authored", "origin": "device"}}  # no source
    assert plan_upserts(hb, existing, now_ms=1) == []  # coords/site preserved


def test_locked_doc_untouched():
    hb = {"devA": {"lat": "1.0", "lon": "2.0", "site": "x", "origin": "device"}}
    existing = {"devA": {"device_id": "devA", "lat": None, "lon": None,
                         "source": "heartbeat", "locked": True}}
    assert plan_upserts(hb, existing, now_ms=1) == []
