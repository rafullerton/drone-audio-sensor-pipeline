"""Reconcile planner: create new, track heartbeat-managed, preserve curated."""

from device_registry_sync.reconcile import plan_upserts


def test_creates_new_device_from_heartbeat():
    hb = {"devNew": {"lat": "28.5", "lon": "-80.6", "site": "north", "origin": "device"}}
    out = plan_upserts(hb, {}, now_ms=10)
    assert len(out) == 1
    d = out[0]
    assert d["id"] == "devNew" and d["device_id"] == "devNew"
    assert (d["lat"], d["lon"]) == (28.5, -80.6)
    assert d["site"] == "north" and d["origin"] == "device"
    assert d["source"] == "heartbeat" and d["registered_at"] == 10


def test_heartbeat_managed_doc_updates_only_on_change():
    existing = {"devA": {"id": "devA", "device_id": "devA", "lat": 1.0, "lon": 2.0,
                         "site": "S", "origin": "device", "source": "heartbeat"}}
    # unchanged -> no write
    same = {"devA": {"lat": "1.0", "lon": "2.0", "site": "S", "origin": "device"}}
    assert plan_upserts(same, existing, now_ms=1) == []
    # moved -> one update
    moved = {"devA": {"lat": "3.0", "lon": "4.0", "site": "S", "origin": "device"}}
    out = plan_upserts(moved, existing, now_ms=99)
    assert len(out) == 1 and (out[0]["lat"], out[0]["lon"]) == (3.0, 4.0)
    assert out[0]["updated_at"] == 99


def test_curated_doc_with_coords_not_overwritten():
    hb = {"devA": {"lat": "1.0", "lon": "2.0", "site": "live", "origin": "argos"}}
    existing = {"devA": {"device_id": "devA", "lat": 28.5, "lon": -80.6,
                         "site": "Patrick", "origin": "argos", "source": "shaw_roster"}}
    assert plan_upserts(hb, existing, now_ms=1) == []


def test_curated_doc_gets_only_empty_fields_filled():
    # INGEST_DEVICE_MAP gap-fill: site/origin set, no coords -> heartbeat fills
    # coords but never changes the curated site/origin.
    hb = {"PHONE-X": {"lat": "5.0", "lon": "6.0", "site": "live", "origin": "live"}}
    existing = {"PHONE-X": {"device_id": "PHONE-X", "lat": None, "lon": None,
                            "site": "Patrick", "origin": "device", "source": "ingest_device_map"}}
    out = plan_upserts(hb, existing, now_ms=7)
    assert len(out) == 1
    d = out[0]
    assert (d["lat"], d["lon"]) == (5.0, 6.0)  # filled
    assert d["site"] == "Patrick" and d["origin"] == "device"  # curated preserved
    assert d["updated_at"] == 7


def test_locked_doc_untouched():
    hb = {"devA": {"lat": "1.0", "lon": "2.0", "site": "x", "origin": "y"}}
    existing = {"devA": {"device_id": "devA", "lat": None, "lon": None,
                         "source": "ingest_device_map", "locked": True}}
    assert plan_upserts(hb, existing, now_ms=1) == []
