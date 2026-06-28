"""Unit tests for the device-registry doc builder (pure; no Cosmos needed)."""

from seed_device_registry import build_registry_docs


def test_shape_and_first_wins_dedupe():
    entries = [
        # coord-bearing roster entry
        {"device_id": "ARGOS-SH003", "lat": 33.97, "lon": -80.44, "site": "Shaw",
         "origin": "argos", "device_type": "bridge", "source": "shaw_roster"},
        # gap-fill (site/origin only) for the SAME device — must not override coords
        {"device_id": "ARGOS-SH003", "site": "other", "origin": "x",
         "source": "ingest_device_map"},
        {"device_id": "WEBCAM-PANAMA", "lat": 8.6, "lon": -80.1, "site": "Panama",
         "origin": "webcam", "device_type": "webcam", "source": "webcam_roster"},
        {"device_id": "", "site": "skip"},  # blank skipped
        {"device_id": None},  # None skipped
    ]
    by_id = {d["device_id"]: d for d in build_registry_docs(entries, now_ms=123)}

    assert set(by_id) == {"ARGOS-SH003", "WEBCAM-PANAMA"}
    a = by_id["ARGOS-SH003"]
    assert a["id"] == "ARGOS-SH003"  # id == device_id (Cosmos doc id)
    assert (a["lat"], a["lon"]) == (33.97, -80.44)
    assert a["site"] == "Shaw" and a["origin"] == "argos"  # first wins, not gap-fill
    assert a["device_type"] == "bridge" and a["source"] == "shaw_roster"
    assert a["status"] == "active" and a["registered_at"] == 123
    assert by_id["WEBCAM-PANAMA"]["origin"] == "webcam"


def test_device_map_gap_fill_has_no_coords():
    docs = build_registry_docs(
        [{"device_id": "PHONE-X", "site": "S", "origin": "device",
          "source": "ingest_device_map"}],
        now_ms=1,
    )
    assert len(docs) == 1
    d = docs[0]
    assert d["device_id"] == "PHONE-X"
    assert d["lat"] is None and d["lon"] is None
    assert d["origin"] == "device" and d["status"] == "active"
