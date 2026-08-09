from __future__ import annotations

import json

from blob_finalizer.latest_state import RedisLatestState


class FakeRedis:
    def __init__(self):
        self.hashes = {}

    def eval(self, _script, _numkeys, key, device, new_ms, payload, *time_fields):
        old = self.hashes.get((key, device))
        if old is not None:
            try:
                decoded = json.loads(old)
            except (TypeError, ValueError):
                return [b"malformed", b""]
            old_ms = None
            for field in time_fields:
                if field and decoded.get(field) is not None:
                    old_ms = decoded[field]
                    break
            if old_ms is None:
                return [b"unknown_time", b""]
            try:
                old_ms = int(old_ms)
            except (TypeError, ValueError):
                return [b"malformed_time", b""]
            if old_ms > int(new_ms):
                return [b"stale", str(old_ms).encode()]
        self.hashes[(key, device)] = payload
        return [b"updated", str(new_ms).encode()]


def test_historical_soh_cannot_overwrite_newer_latest_view():
    redis = FakeRedis()
    redis.hashes[("sensors:soh", "DEV")] = json.dumps({
        "sohReportedAtMs": 2_000,
        "batteryPercent": 80,
    })
    latest = RedisLatestState(redis)
    assert not latest.update_soh("DEV", {
        "captured_ms": 1_000,
        "sohReportedAtMs": 1_000,
        "batteryPercent": 20,
    })
    assert json.loads(redis.hashes[("sensors:soh", "DEV")])["batteryPercent"] == 80


def test_newer_soh_updates_current_shape_without_durable_index_fields():
    redis = FakeRedis()
    latest = RedisLatestState(redis)
    assert latest.update_soh("DEV", {
        "id": "DEV:2000",
        "device_id": "DEV",
        "captured_ms": 2_000,
        "sohReportedAtMs": 2_000,
        "batteryPercent": 90,
    })
    record = json.loads(redis.hashes[("sensors:soh", "DEV")])
    assert record == {"batteryPercent": 90, "sohReportedAtMs": 2_000}


def test_audio_liveness_uses_capture_timestamp_cas():
    redis = FakeRedis()
    latest = RedisLatestState(redis)
    kwargs = dict(
        received_ms=2_100,
        site="Jordan",
        origin="gov",
        sample_rate=16_000,
        ring="owa",
        latitude=31.5,
        longitude=36.5,
        altitude=None,
    )
    assert latest.update_audio("DEV", captured_ms=2_000, **kwargs)
    assert not latest.update_audio("DEV", captured_ms=1_999, **kwargs)
    record = json.loads(redis.hashes[("sensors:audio", "DEV")])
    assert record["last_ms"] == 2_000
    assert record["ring"] == "owa"
    assert record["sample_rate"] == "16000"


def test_metadata_with_unknown_existing_time_fails_closed():
    redis = FakeRedis()
    redis.hashes[("sensors:gov_meta", "DEV")] = json.dumps({
        "meta": {"legacy": True}, "recv_ms": 999,
    })
    latest = RedisLatestState(redis, clock_ms=lambda: 3_000)
    assert not latest.update_metadata(
        "DEV", captured_ms=2_000, metadata={"new": True}
    )
    assert json.loads(redis.hashes[("sensors:gov_meta", "DEV")])["meta"] == {
        "legacy": True
    }


def test_newer_metadata_is_ordered_by_capture_not_receive_time():
    redis = FakeRedis()
    latest = RedisLatestState(redis, clock_ms=lambda: 9_999)
    assert latest.update_metadata(
        "DEV", captured_ms=2_000, metadata={"value": "new"}
    )
    assert not latest.update_metadata(
        "DEV", captured_ms=1_000, metadata={"value": "old-dump"}
    )
    record = json.loads(redis.hashes[("sensors:gov_meta", "DEV")])
    assert record["meta"]["value"] == "new"
    assert record["recv_ms"] == 9_999


def test_malformed_existing_json_is_never_blindly_replaced():
    redis = FakeRedis()
    redis.hashes[("sensors:audio", "DEV")] = "not-json"
    latest = RedisLatestState(redis)
    assert not latest.update_audio(
        "DEV",
        captured_ms=2_000,
        received_ms=2_001,
        site="S",
        origin="gov",
        sample_rate=8_000,
        ring="quad",
        latitude=None,
        longitude=None,
        altitude=None,
    )
    assert redis.hashes[("sensors:audio", "DEV")] == "not-json"
