"""attach_soh embeds a sensor_info header + EVERY SoH record (verbatim) into the
manifest, so an archived hour is self-describing. See archiver.soh."""
from archiver.soh import attach_soh


def _manifest():
    return {"device_id": "PATRICK-003", "site": "Patrick", "origin": "device",
            "sample_rate": 8000, "first_captured_ms": 1000, "last_captured_ms": 5000}


def test_embeds_every_record_and_header():
    recs = [
        {"captured_ms": 1000, "battery_percent": 90, "temperature_c": 30},
        {"captured_ms": 3000, "battery_percent": 88, "temperature_c": 31},
        {"captured_ms": 5000, "battery_percent": 86,
         "location": {"lat": 28.2, "lon": -80.6}, "firmware": "1.4.2"},
    ]
    m = attach_soh(_manifest(), recs)
    # EVERY record, verbatim — not a summary.
    assert m["soh_records"] == recs
    info = m["sensor_info"]
    assert (info["device_id"], info["site"], info["sample_rate"]) == ("PATRICK-003", "Patrick", 8000)
    assert info["soh_record_count"] == 3
    assert info["first_soh_ms"] == 1000 and info["last_soh_ms"] == 5000
    # Current state = newest heartbeat verbatim (carries location + basic health).
    assert info["latest"] == recs[-1]
    assert info["latest"]["location"] == {"lat": 28.2, "lon": -80.6}


def test_empty_is_safe():
    info = attach_soh(_manifest(), [])["sensor_info"]
    assert info["soh_record_count"] == 0
    assert info["latest"] is None and info["first_soh_ms"] is None


def test_reflush_replaces_not_appends():
    # A re-flush re-queries the [first,last] window; attach must REPLACE both keys.
    m = attach_soh(_manifest(), [{"captured_ms": 1000}])
    m = attach_soh(m, [{"captured_ms": 1000}, {"captured_ms": 2000}])
    assert len(m["soh_records"]) == 2
    assert m["sensor_info"]["soh_record_count"] == 2
