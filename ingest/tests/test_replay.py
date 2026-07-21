"""Atomic replay/dedup Lua script tests (against fakeredis with Lua)."""

from __future__ import annotations

import asyncio

import pytest
from fakeredis import aioredis as fake_aioredis

from ingest.config import Config
from ingest.redis_sink import REPLAY_SCRIPT, RedisSink, ReplayRejected


def _sink(window: int = 2):
    cfg = Config()
    cfg.replay_window = window
    client = fake_aioredis.FakeRedis()
    sink = RedisSink(cfg)
    sink._client = client
    sink._replay = client.register_script(REPLAY_SCRIPT)
    return sink, client, cfg


async def _pub(sink, *, message_id, seq, kid="KID-A", boot_id="boot-1"):
    return await sink.publish_burst_verified(
        device_id="GRANITE-004", session_id="s", seq=seq, sample_rate=16000,
        codec="flac", duration_ms=5000, captured_ms=1, latitude=None,
        longitude=None, altitude=None, site_label="Patrick", origin="device",
        audio=b"flacbytes", message_id=message_id, boot_id=boot_id, kid=kid,
    )


def test_first_write_succeeds_then_xlen_one():
    async def scenario():
        sink, client, cfg = _sink()
        msg_id = await _pub(sink, message_id="m1", seq=1)
        assert msg_id  # a stream id was returned
        assert await client.xlen(cfg.stream_key) == 1
    asyncio.run(scenario())


def test_duplicate_message_id_rejected():
    async def scenario():
        sink, client, cfg = _sink()
        await _pub(sink, message_id="m1", seq=1)
        with pytest.raises(ReplayRejected) as ei:
            await _pub(sink, message_id="m1", seq=2)
        assert ei.value.reason == "DUP"
        assert await client.xlen(cfg.stream_key) == 1  # not written twice
    asyncio.run(scenario())


def test_duplicate_sequence_rejected():
    async def scenario():
        sink, _, _ = _sink()
        await _pub(sink, message_id="m1", seq=5)
        with pytest.raises(ReplayRejected) as ei:
            await _pub(sink, message_id="m2", seq=5)  # new msgid, replayed seq
        assert ei.value.reason == "DUP_SEQ"
    asyncio.run(scenario())


def test_stale_sequence_outside_window_rejected():
    async def scenario():
        sink, _, _ = _sink(window=2)
        await _pub(sink, message_id="m1", seq=10)
        with pytest.raises(ReplayRejected) as ei:
            await _pub(sink, message_id="m2", seq=5)  # 5 <= 10 - 2
        assert ei.value.reason == "STALE"
    asyncio.run(scenario())


def test_recorder_recycle_epoch_reset_accepted():
    """Gen 3.46 recycle restarts seq at 0 under the SAME boot_id; against a large
    high-water that must be accepted as a new epoch (not STALE) or audio dies."""
    async def scenario():
        sink, client, cfg = _sink(window=256)
        for s in range(0, 700):                      # climb to a real high-water
            await _pub(sink, message_id=f"a{s}", seq=s)
        # a genuine mid-range replay (seq >= 64) is still STALE at high water
        with pytest.raises(ReplayRejected) as ei:
            await _pub(sink, message_id="replay300", seq=300)
        assert ei.value.reason == "STALE"
        # recycle: seq restarts at 0 under the same boot -> accepted as new epoch
        await _pub(sink, message_id="reset0", seq=0)
        await _pub(sink, message_id="reset1", seq=1)
        assert await client.xlen(cfg.stream_key) == 702   # 700 climb + 2 resets
    asyncio.run(scenario())


def test_in_window_out_of_order_accepted():
    async def scenario():
        sink, client, cfg = _sink(window=5)
        await _pub(sink, message_id="m1", seq=10)
        await _pub(sink, message_id="m2", seq=8)  # within window, fresh
        assert await client.xlen(cfg.stream_key) == 2
    asyncio.run(scenario())


def test_revoked_kid_rejected():
    async def scenario():
        sink, client, cfg = _sink()
        await client.sadd(cfg.revoked_set, b"KID-A")
        with pytest.raises(ReplayRejected) as ei:
            await _pub(sink, message_id="m1", seq=1, kid="KID-A")
        assert ei.value.reason == "REVOKED"
        assert await client.xlen(cfg.stream_key) == 0
    asyncio.run(scenario())
