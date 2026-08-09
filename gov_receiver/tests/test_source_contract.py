from gov_receiver.source_contract import (
    device_fallback,
    normalize_soh,
    parse_start_ms,
    resolve_route,
)


def test_timestamp_parser_does_not_round_long_fraction_into_next_ms():
    assert parse_start_ms("2026-08-08 12:34:56.9999999") == 1_786_192_496_999
    assert parse_start_ms("bad") is None
    assert parse_start_ms("2026-08-08 12:34:56.x") is None


def test_route_contract_covers_pin_hold_us_and_foreign():
    locate = lambda lat, lon: {
        "site": "South Carolina" if lat > 0 else "Australia",
        "us": lat > 0,
    }
    args = dict(
        locate=locate,
        quad_stream="audio_bursts",
        owa_stream="audio_bursts_owa",
        hold_stream="audio_bursts_hold",
    )
    pinned = resolve_route(
        {"device_id": "MV32A", "location": {"latitude": 0, "longitude": 0}},
        **args,
    )
    assert (pinned.site, pinned.ring, pinned.latitude) == ("Jordan", "owa", 31.425)

    held = resolve_route({"device_id": "NOFIX"}, **args)
    assert (held.site, held.ring) == ("Null Island", "hold")

    domestic = resolve_route(
        {"device_id": "SH001", "group": "SH", "location": {"latitude": 1, "longitude": 2}},
        **args,
    )
    assert (domestic.site, domestic.ring) == ("Shaw", "quad")

    foreign = resolve_route(
        {"group": "GE", "location": {"latitude": -1, "longitude": 2}},
        **args,
    )
    assert foreign.device_id == device_fallback("GE", -1, 2)
    assert (foreign.site, foreign.ring) == ("Australia", "owa")


def test_soh_contract_is_the_same_history_and_manifest_record():
    record = normalize_soh(
        {"soh": {"battery_percent": 91.7, "temperature_c": 22.34}},
        captured_ms=1234,
        latitude=31.5,
        longitude=36.5,
        altitude=650,
    )
    assert record == {
        "captured_ms": 1234,
        "sohReportedAtMs": 1234,
        "deviceType": "ENSCO station",
        "batteryPercent": 91,
        "batteryTemperatureDeciC": 223,
        "latitude": 31.5,
        "longitude": 36.5,
        "altitude": 650,
        "location": {
            "ts": 1234,
            "accM": None,
            "lat": 31.5,
            "lon": 36.5,
        },
    }
