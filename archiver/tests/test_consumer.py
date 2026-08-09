"""Redis PEL reclaim safety tests."""

import asyncio
import hashlib

from archiver.config import Config
from archiver.consumer import StreamConsumer

_SOURCE_ID = "c" * 64
_INTERVAL_KEY = "b" * 64
_PCM_SHA256 = "a" * 64
_BURST_ID = hashlib.sha256(f"{_INTERVAL_KEY}|{_PCM_SHA256}".encode()).hexdigest()


class FakeRedis:
    def __init__(self):
        self.acked = []

    async def xpending_range(self, _stream, _group, min, max, count):
        if min == "-":
            return [{"message_id": b"1-0", "time_since_delivered": 120_000}]
        return []

    async def xclaim(self, _stream, _group, _consumer, _min_idle_ms, ids):
        # Redis may return an empty field map for a PEL reference whose stream
        # entry was removed by MAXLEN trimming.
        return [(ids[0], {})]

    async def xack(self, _stream, _group, *ids):
        self.acked.extend(ids)


class FakeReadRedis:
    async def xreadgroup(self, *_args, **_kwargs):
        return [(b"audio_bursts_owa", [(b"42-0", {
            b"device_id": b"OWA-1",
            b"seq": b"7",
            b"captured_ms": b"1000",
            b"sample_rate": b"8000",
            b"epoch_start_sample": b"8000",
            b"timebase_hz": b"8000",
            b"source_id": _SOURCE_ID.upper().encode(),
            b"interval_key": _INTERVAL_KEY.upper().encode(),
            b"pcm_sha256": _PCM_SHA256.upper().encode(),
            b"burst_id": _BURST_ID.upper().encode(),
            b"audio": b"flac",
        })])]


class FakePagedTrimRedis:
    def __init__(self, count=130):
        self.ids = [f"{i}-0".encode() for i in range(1, count + 1)]

    async def xpending_range(self, _stream, _group, min, max, count):
        del max
        start = 0 if min == "-" else self.ids.index(min)
        return [
            {"message_id": msg_id, "time_since_delivered": 120_000}
            for msg_id in self.ids[start:start + count]
        ]

    async def xclaim(self, _stream, _group, _consumer, _min_idle_ms, ids):
        return [(msg_id, {}) for msg_id in ids]

    async def xack(self, *_args):
        raise AssertionError("unproven trimmed references must not be ACKed")


class FakeReceiptPipeline:
    def __init__(self):
        self.calls = []

    def sadd(self, key, value):
        self.calls.append(("sadd", key, value))

    def expire(self, key, ttl):
        self.calls.append(("expire", key, ttl))

    async def execute(self):
        return [1, True]


class FakeReceiptRedis:
    def __init__(self):
        self.pipe = FakeReceiptPipeline()

    def pipeline(self, transaction):
        assert transaction is True
        return self.pipe


def test_reclaim_reports_trimmed_reference_without_acking_it():
    consumer = StreamConsumer(Config())
    redis = FakeRedis()
    consumer._client = redis

    bursts, scanned, trimmed = asyncio.run(
        consumer.reclaim_orphans(min_idle_ms=60_000)
    )

    assert bursts == []
    assert scanned == 1
    assert trimmed == [b"1-0"]
    assert redis.acked == []                         # caller must prove durable copy first


def test_bounded_reclaim_cursor_advances_past_unresolved_tombstones():
    consumer = StreamConsumer(Config())
    consumer._client = FakePagedTrimRedis()

    first = asyncio.run(consumer.reclaim_orphans(
        min_idle_ms=60_000,
        max_total=64,
        return_cursor=True,
    ))
    second = asyncio.run(consumer.reclaim_orphans(
        min_idle_ms=60_000,
        max_total=64,
        start_cursor=first[3],
        return_cursor=True,
    ))
    third = asyncio.run(consumer.reclaim_orphans(
        min_idle_ms=60_000,
        max_total=64,
        start_cursor=second[3],
        return_cursor=True,
    ))

    assert first[1:] == (64, consumer._client.ids[:64], b"64-0", False)
    assert second[1:] == (64, consumer._client.ids[64:128], b"128-0", False)
    assert third[1:] == (2, consumer._client.ids[128:], "-", True)


def test_main_stream_can_explicitly_bypass_stream_local_voice_verdicts():
    cfg = Config()
    cfg.redis.stream_key = "audio_bursts_owa"
    cfg.redis.main_bypass_voice = True
    consumer = StreamConsumer(cfg)
    consumer._client = FakeReadRedis()

    pairs = asyncio.run(consumer.read())

    assert len(pairs) == 1
    assert pairs[0][1].src_stream == "audio_bursts_owa"
    assert pairs[0][1].bypass_voice is True
    assert pairs[0][1].source_id == _SOURCE_ID
    assert pairs[0][1].interval_key == _INTERVAL_KEY
    assert pairs[0][1].pcm_sha256 == _PCM_SHA256
    assert pairs[0][1].burst_id == _BURST_ID
    assert pairs[0][1].epoch_start_sample == 8000
    assert pairs[0][1].timebase_hz == 8000


def test_legacy_stream_entry_has_empty_semantic_identity():
    fields = {
        b"device_id": b"legacy",
        b"seq": b"1",
        b"captured_ms": b"1000",
        b"sample_rate": b"8000",
        b"audio": b"flac",
    }

    burst = StreamConsumer._to_burst(b"1-0", fields)

    assert (burst.source_id, burst.interval_key, burst.pcm_sha256, burst.burst_id) == (
        "", "", "", "",
    )
    assert burst.epoch_start_sample is None
    assert burst.timebase_hz is None


def test_blob_generation_source_id_preserves_case_and_routing_fields():
    source_id = 'GovAccount/inbound/Folder/Packet.ZIP@"ETag-7"'
    fields = {
        b"device_id": b"blob",
        b"seq": b"1",
        b"captured_ms": b"1000",
        b"sample_rate": b"8000",
        b"audio": b"flac",
        b"archive_mode": b"blob_source",
        b"source_alias": b"gov-primary",
        b"source_id": source_id.encode(),
        b"source_sha256": ("A" * 64).encode(),
    }

    burst = StreamConsumer._to_burst(b"1-0", fields)

    assert burst.source_id == source_id
    assert burst.source_sha256 == "a" * 64
    assert burst.archive_mode == "blob_source"
    assert burst.source_alias == "gov-primary"


def test_durability_receipt_add_and_ttl_refresh_are_one_transaction():
    consumer = StreamConsumer(Config())
    redis = FakeReceiptRedis()
    consumer._client = redis

    asyncio.run(consumer.record_durability_receipt(
        "source", "burst", prefix="archive:durable:", ttl_seconds=7200,
    ))

    assert redis.pipe.calls == [
        ("sadd", "archive:durable:source", "burst"),
        ("expire", "archive:durable:source", 7200),
    ]
