from __future__ import annotations

from collections import defaultdict

import pytest

from blob_finalizer.admission import (
    ConsumerGroupHeadroomRule,
    Disposition,
    LiveAdmissionController,
    LiveEvent,
    RedisHeadroom,
)


class FakeRedis:
    def __init__(self, now_ms: int) -> None:
        self.now_ms = now_ms
        self.entries = defaultdict(list)
        self.dedupe = {}
        self.tokens = None
        self.updated_ms = None
        self.eval_calls = 0

    def time(self):
        return self.now_ms // 1000, (self.now_ms % 1000) * 1000

    def eval(self, _script, numkeys, *args):
        assert numkeys == 3
        self.eval_calls += 1
        stream, _token_key, dedupe_key = args[:3]
        eligible = int(args[3])
        rate = float(args[4])
        capacity = float(args[5])
        fields = dict(zip(args[8::2], args[9::2]))
        if self.now_ms > eligible:
            return [b"expired", str(self.now_ms).encode()]
        if dedupe_key in self.dedupe:
            return [b"duplicate", self.dedupe[dedupe_key].encode(), str(self.now_ms).encode()]
        if self.tokens is None:
            self.tokens = capacity
        else:
            self.tokens = min(
                capacity,
                self.tokens + max(0, self.now_ms - self.updated_ms) * rate / 1000,
            )
        self.updated_ms = self.now_ms
        if self.tokens < 1:
            wait = int(((1 - self.tokens) * 1000 / rate) + 0.999)
            return [b"wait", str(wait).encode(), str(self.now_ms).encode()]
        self.tokens -= 1
        redis_id = f"{self.now_ms}-{len(self.entries[stream])}"
        self.entries[stream].append((redis_id, fields))
        self.dedupe[dedupe_key] = redis_id
        return [b"published", redis_id.encode(), str(self.now_ms).encode()]


class FakeGroupRedis:
    """Redis 6-shaped group metadata (no Redis 7 ``lag`` field)."""

    def __init__(self):
        self.groups = {
            "audio_bursts_owa": [
                {
                    b"name": b"detector",
                    b"consumers": 3,
                    b"pending": 2,
                    b"last-delivered-id": b"2000000-1",
                }
            ],
            "detections": [
                {
                    b"name": b"tak-publisher",
                    b"consumers": 1,
                    b"pending": 0,
                    b"last-delivered-id": b"2000100-0",
                }
            ],
        }
        self.latest = {
            "audio_bursts_owa": [(b"2000200-0", {b"audio": b"x"})],
            "detections": [(b"2000100-2", {b"kind": b"detection"})],
        }
        self.xinfo_calls = []

    def xinfo_groups(self, stream):
        self.xinfo_calls.append(stream)
        return self.groups[stream]

    def xrevrange(self, stream, *, max, min, count):
        assert (max, min, count) == ("+", "-", 1)
        return self.latest[stream]


def _headroom_rule(
    *,
    admission_stream="audio_bursts_owa",
    stream="audio_bursts_owa",
    group="detector",
    max_pending=10,
    max_lag_ms=1_000,
):
    return ConsumerGroupHeadroomRule(
        admission_stream=admission_stream,
        stream=stream,
        group=group,
        max_pending=max_pending,
        max_lag_ms=max_lag_ms,
    )


def test_consumer_group_headroom_uses_redis6_pending_and_id_time_lag():
    redis = FakeGroupRedis()
    probe = RedisHeadroom(
        redis,
        [
            _headroom_rule(),
            _headroom_rule(
                stream="detections",
                group="tak-publisher",
                max_pending=5,
                max_lag_ms=500,
            ),
        ],
    )

    assert probe("audio_bursts_owa") == (True, "")
    assert redis.xinfo_calls == ["audio_bursts_owa", "detections"]


def test_consumer_group_headroom_blocks_at_pending_ceiling():
    redis = FakeGroupRedis()
    redis.groups["audio_bursts_owa"][0][b"pending"] = 10

    ok, reason = RedisHeadroom(redis, [_headroom_rule()])("audio_bursts_owa")

    assert not ok
    assert "pending at ceiling (10/10)" in reason


def test_consumer_group_headroom_blocks_at_delivery_lag_ceiling():
    redis = FakeGroupRedis()
    redis.latest["audio_bursts_owa"] = [(b"2001000-0", {})]

    ok, reason = RedisHeadroom(redis, [_headroom_rule()])("audio_bursts_owa")

    assert not ok
    assert "delivery lag at ceiling (1000ms/1000ms)" in reason


def test_consumer_group_headroom_fails_closed_for_missing_group_or_route():
    redis = FakeGroupRedis()
    redis.groups["audio_bursts_owa"] = []
    probe = RedisHeadroom(redis, [_headroom_rule()])

    ok, reason = probe("audio_bursts_owa")
    assert not ok
    assert "required consumer group 'detector' is missing" in reason

    ok, reason = probe("audio_bursts")
    assert not ok
    assert reason == "no consumer headroom rules configured for audio_bursts"


def test_consumer_group_headroom_accepts_valid_empty_group_stream():
    redis = FakeGroupRedis()
    redis.groups["audio_bursts_owa"][0].update(
        {b"pending": 0, b"last-delivered-id": b"0-0"}
    )
    redis.latest["audio_bursts_owa"] = []

    assert RedisHeadroom(redis, [_headroom_rule()])("audio_bursts_owa") == (
        True,
        "",
    )


def test_consumer_group_headroom_fails_closed_on_malformed_redis_metadata():
    redis = FakeGroupRedis()
    del redis.groups["audio_bursts_owa"][0][b"last-delivered-id"]

    ok, reason = RedisHeadroom(redis, [_headroom_rule()])("audio_bursts_owa")

    assert not ok
    assert reason.startswith(
        "headroom probe failed for audio_bursts_owa/detector:"
    )


def test_consumer_group_headroom_rejects_duplicate_rules():
    rule = _headroom_rule()
    with pytest.raises(ValueError, match="duplicate consumer headroom rule"):
        RedisHeadroom(FakeGroupRedis(), [rule, rule])


def _event(now: int, *, captured_ms=None, event_id="event-1", offset=0, channel=0):
    return LiveEvent(
        stream="audio_bursts_owa",
        maxlen=20_000,
        device_id="GOV-1",
        captured_ms=now if captured_ms is None else captured_ms,
        sample_rate=16_000,
        duration_ms=5_000,
        audio=b"flac",
        event_id=event_id,
        source_id="source-immutable",
        source_sha256="a" * 64,
        source_channel=channel,
        source_offset_samples=offset,
        site="Jordan",
        seq=offset // 80_000,
    )


def _controller(redis, **kwargs):
    def sleep(seconds):
        redis.now_ms += int(seconds * 1000)

    options = {
        "sleep": sleep,
        "rate_per_second": 100,
        "token_capacity": 10,
        "max_wait_ms": 60_000,
    }
    options.update(kwargs)
    return LiveAdmissionController(redis, **options)


def test_historical_and_invalid_intervals_never_call_xadd():
    now = 2_000_000_000
    redis = FakeRedis(now)
    controller = _controller(redis)
    historical = controller.admit(_event(now, captured_ms=now - 1_800_001))
    invalid = controller.admit(_event(now, captured_ms=0, event_id="invalid"))
    future = controller.admit(
        _event(now, captured_ms=now + 300_001, event_id="future")
    )
    assert [historical.disposition, invalid.disposition, future.disposition] == [
        Disposition.ARCHIVE_ONLY_AGE,
        Disposition.ARCHIVE_ONLY_INVALID_TIME,
        Disposition.ARCHIVE_ONLY_FUTURE_TIME,
    ]
    assert redis.eval_calls == 0
    assert not redis.entries


def test_trusted_blob_contract_is_stamped_and_not_overrideable():
    now = 2_000_000_000
    redis = FakeRedis(now)
    event = _event(now)
    event = LiveEvent(
        **{
            **event.__dict__,
            "extra_fields": {"archive_mode": "stream", "custom": "yes"},
        }
    )
    result = _controller(redis).admit(event)
    assert result.disposition == Disposition.PUBLISHED
    _, fields = redis.entries[event.stream][0]
    assert fields["schema_version"] == "2"
    assert fields["archive_mode"] == "blob_source"
    assert fields["source_id"] == event.source_id
    assert fields["source_sha256"] == "a" * 64
    assert fields["event_id"] == event.event_id
    assert fields["eligible_until_ms"] == str(now + 1_800_000)
    assert fields["custom"] == "yes"


def test_retry_is_atomic_duplicate_and_does_not_xadd_twice():
    now = 2_000_000_000
    redis = FakeRedis(now)
    controller = _controller(redis)
    first = controller.admit(_event(now))
    second = controller.admit(_event(now))
    assert first.disposition == Disposition.PUBLISHED
    assert second.disposition == Disposition.DUPLICATE
    assert second.redis_id == first.redis_id
    assert len(redis.entries["audio_bursts_owa"]) == 1


def test_interval_expiring_while_waiting_for_headroom_becomes_archive_only():
    now = 2_000_000_000
    redis = FakeRedis(now)

    def no_headroom(_stream):
        return False, "validator queue full"

    controller = _controller(
        redis,
        live_window_ms=1_000,
        headroom=no_headroom,
        headroom_poll_ms=250,
    )
    result = controller.admit(_event(now, captured_ms=now - 900))
    assert result.disposition == Disposition.EXPIRED_WHILE_WAITING
    assert result.reason == "validator queue full"
    assert redis.eval_calls == 0


def test_atomic_pre_xadd_recheck_catches_expiration_after_probe():
    now = 2_000_000_000
    redis = FakeRedis(now)

    def headroom(_stream):
        redis.now_ms += 101
        return True, ""

    controller = _controller(redis, live_window_ms=100, headroom=headroom)
    result = controller.admit(_event(now))
    assert result.disposition == Disposition.EXPIRED_WHILE_WAITING
    assert not redis.entries


def test_global_token_rate_is_bounded_without_reordering():
    now = 2_000_000_000
    redis = FakeRedis(now)

    def sleep(seconds):
        redis.now_ms += int(seconds * 1000)

    controller = LiveAdmissionController(
        redis,
        sleep=sleep,
        rate_per_second=2,
        token_capacity=1,
        max_wait_ms=2_000,
        batch_size=2,
    )
    events = [
        _event(now, event_id=f"event-{i}", offset=i * 80_000)
        for i in range(3)
    ]
    results = controller.admit_ordered(reversed(events))
    assert [r.disposition for r in results] == [Disposition.PUBLISHED] * 3
    published = redis.entries["audio_bursts_owa"]
    assert [row[1]["event_id"] for row in published] == [
        "event-0", "event-1", "event-2"
    ]
    assert int(published[1][0].split("-")[0]) - int(published[0][0].split("-")[0]) >= 500


def test_bounded_headroom_wait_returns_unsettled_deferred_result():
    now = 2_000_000_000
    redis = FakeRedis(now)
    controller = _controller(
        redis,
        headroom=lambda _stream: (False, "detector lag"),
        max_wait_ms=500,
        headroom_poll_ms=100,
    )
    result = controller.admit(_event(now))
    assert result.disposition == Disposition.DEFERRED_HEADROOM
    assert not result.settled
    assert result.waited_ms == 500
    assert controller.counters["deferred_headroom"] == 1


def test_deferred_channel_tail_does_not_overtake_but_other_channel_continues():
    now = 2_000_000_000
    redis = FakeRedis(now)
    calls = 0

    def headroom(_stream):
        nonlocal calls
        calls += 1
        # First channel defers; controller then moves to the independent channel.
        return (calls > 2, "busy")

    controller = _controller(
        redis, headroom=headroom, max_wait_ms=2, headroom_poll_ms=1,
    )
    events = [
        _event(now, event_id="c0-0", channel=0, offset=0),
        _event(now, event_id="c0-1", channel=0, offset=80_000),
        _event(now, event_id="c1-0", channel=1, offset=0),
    ]
    results = controller.admit_ordered(events)
    assert [r.event_id for r in results] == ["c0-0", "c1-0"]
    assert results[0].disposition == Disposition.DEFERRED_HEADROOM
    assert results[1].disposition == Disposition.PUBLISHED
