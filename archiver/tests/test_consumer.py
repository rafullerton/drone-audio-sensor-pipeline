"""Redis PEL reclaim safety tests."""

import asyncio

from archiver.config import Config
from archiver.consumer import StreamConsumer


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
            b"audio": b"flac",
        })])]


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
