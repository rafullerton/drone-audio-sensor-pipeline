"""Durable pre-ACK outbox: persist-before-ack, recover-on-restart, delete-on-flush.

With OUTBOX_ENABLED the archiver writes each read burst to a durable blob BEFORE
acking it (main.Archiver._intake), re-buckets any un-compacted outbox burst on
startup (._recover_outbox), and deletes a bucket's outbox blobs once its hour is
archived (._finalize). The point is that once a burst is acked its audio no longer
depends on the short-retention, MAXLEN-trimmed Redis stream — a crash between ack
and the hourly flush recovers it from the outbox.

These exercise that contract with in-memory fakes for the blob store + stream
consumer (the two collaborators _intake/_recover_outbox/_finalize touch). No Azure
or Redis. Sync tests drive the coroutines with asyncio.run so no pytest-asyncio.
"""
import asyncio
import datetime as dt
import hashlib
from unittest.mock import AsyncMock, Mock

import pytest

from archiver.config import Config
from archiver.main import Archiver
from archiver.packager import Burst, package

_EPOCH = dt.datetime(2026, 8, 8, 12, 0, 0, tzinfo=dt.timezone.utc)


class FakeBlob:
    """In-memory stand-in for BlobStore's outbox surface (write/delete/recover)."""

    def __init__(self, fail_seq=frozenset()):
        self.outbox = {}          # name -> metadata dict (carrying the flac)
        self.fail_seq = set(fail_seq)
        self.now = _EPOCH         # write-time stamp; tests move it to age blobs

    def write_outbox(self, *, origin, device_id, seq, captured_ms, msg_id, flac,
                     sample_rate, site, codec, bypass_voice, src_stream,
                     source_id="", interval_key="", pcm_sha256="", burst_id="",
                     epoch_start_sample=None, timebase_hz=None):
        if seq in self.fail_seq:
            raise RuntimeError(f"blob down (seq {seq})")
        prefix = "sim" if origin == "sim" else "prod"
        stream = src_stream or "main"
        name = f"outbox/{prefix}/{device_id}/{stream}_{captured_ms}_{seq}_{msg_id or 'x'}.flac"
        self.outbox[name] = dict(
            origin=origin, device_id=device_id, seq=str(seq),
            captured_ms=str(captured_ms), sample_rate=str(sample_rate),
            site=site, codec=codec, bypass_voice="1" if bypass_voice else "0",
            src_stream=src_stream, msg_id=msg_id or "", flac=flac,
            source_id=source_id, interval_key=interval_key,
            source_ids=source_id,
            pcm_sha256=pcm_sha256, burst_id=burst_id,
            epoch_start_sample=epoch_start_sample, timebase_hz=timebase_hz,
            last_modified=self.now)          # stamp write time for the age filter
        return name

    def delete_outbox(self, names, expected_sources_by_name=None):
        del expected_sources_by_name
        for n in names or []:
            self.outbox.pop(n, None)

    def recover_outbox(self, modified_before=None):
        for name, md in list(self.outbox.items()):
            lm = md.get("last_modified")
            if modified_before is not None and lm is not None and lm > modified_before:
                continue                     # too new — skip (mirrors the real age filter)
            yield dict(
                name=name, flac=md["flac"], device_id=md["device_id"],
                origin=md["origin"], seq=int(md["seq"]),
                captured_ms=int(md["captured_ms"]), sample_rate=int(md["sample_rate"]),
                site=md["site"], codec=md["codec"],
                bypass_voice=md["bypass_voice"] == "1", src_stream=md["src_stream"],
                msg_id=(md["msg_id"] or None), source_id=md.get("source_id", ""),
                source_ids=[s for s in md.get("source_ids", "").split(",") if s],
                interval_key=md.get("interval_key", ""),
                pcm_sha256=md.get("pcm_sha256", ""), burst_id=md.get("burst_id", ""),
                epoch_start_sample=md.get("epoch_start_sample"),
                timebase_hz=md.get("timebase_hz"),
                last_modified=lm)

    def durable_outbox_msg_ids(self, *, stream_key, msg_ids, default_stream):
        wanted = {m.decode() if isinstance(m, bytes) else str(m) for m in msg_ids}
        return {
            md["msg_id"]
            for md in self.outbox.values()
            if md["msg_id"] in wanted
            and (md["src_stream"] or default_stream) == stream_key
        }


class FakeConsumer:
    def __init__(self):
        self.acked = []
        self.read_calls = 0
        self.receipts = []
        self.voice_verdicts = {}

    @property
    def _bypass_streams(self):
        return []

    @property
    def _main_bypass_voice(self):
        return False

    async def ack(self, ids, stream_key=""):
        self.acked.extend(list(ids))

    async def read(self):
        self.read_calls += 1
        return []

    async def fetch_voice_verdicts(self, msg_ids):
        return {
            msg_id: self.voice_verdicts[msg_id]
            for msg_id in msg_ids
            if msg_id in self.voice_verdicts
        }

    async def record_durability_receipt(
        self, source_id, burst_id, *, prefix, ttl_seconds,
    ):
        self.receipts.append((source_id, burst_id, prefix, ttl_seconds))


def _cfg():
    c = Config()
    c.outbox_enabled = True
    c.batch.window_seconds = 900
    c.batch.suppression_seconds = 0
    c.batch.max_open_seconds = 100_000       # keep buckets open; we pop_all explicitly
    c.skip_origins = frozenset({"sim"})
    return c


def _archiver(blob, consumer, cfg=None):
    a = Archiver(cfg or _cfg())
    a._blob = blob
    # ArchivePublisher owns the canonical commit boundary in current builds.
    if hasattr(a, "_publisher"):
        a._publisher._blob = blob
    a._consumer = consumer
    a._outbox = True
    return a


def _burst(seq, origin="prod", src_stream=""):
    return Burst(device_id="DEV", origin=origin, seq=seq,
                 captured_ms=1000 + seq * 5000, sample_rate=8000, site="S",
                 flac=b"flac" + bytes([seq % 256]), src_stream=src_stream)


def _semantic_burst(seq, *, source="source-a"):
    burst = _burst(seq, src_stream="audio_bursts_owa")
    burst.source_id = hashlib.sha256(source.encode()).hexdigest()
    burst.interval_key = hashlib.sha256(f"interval-{seq}".encode()).hexdigest()
    burst.pcm_sha256 = hashlib.sha256(burst.flac).hexdigest()
    burst.burst_id = hashlib.sha256(
        f"{burst.interval_key}|{burst.pcm_sha256}".encode()
    ).hexdigest()
    return burst


def test_semantic_intake_records_receipt_before_ack():
    blob = FakeBlob()
    con = FakeConsumer()
    burst = _semantic_burst(1)
    a = _archiver(blob, con)

    asyncio.run(a._intake([(b"1-0", burst)], a._cfg.skip_origins))

    assert con.receipts == [(
        burst.source_id, burst.burst_id, "archive:durable:", 7200,
    )]
    assert con.acked == [b"1-0"]


def test_partial_outbox_failure_has_no_receipt_or_ack_for_failed_burst():
    blob = FakeBlob(fail_seq={2})
    con = FakeConsumer()
    first, failed = _semantic_burst(1), _semantic_burst(2)
    a = _archiver(blob, con)

    asyncio.run(a._intake(
        [(b"1-0", first), (b"2-0", failed)], a._cfg.skip_origins,
    ))

    assert [receipt[1] for receipt in con.receipts] == [first.burst_id]
    assert con.acked == [b"1-0"]
    assert ("audio_bursts_owa", b"2-0") in a._outbox_retry


def test_receipt_redis_error_leaves_durable_burst_pending_and_unacked():
    class ReceiptFailConsumer(FakeConsumer):
        async def record_durability_receipt(self, *_args, **_kwargs):
            raise RuntimeError("redis receipt unavailable")

    blob = FakeBlob()
    con = ReceiptFailConsumer()
    burst = _semantic_burst(1)
    a = _archiver(blob, con)

    asyncio.run(a._intake([(b"1-0", burst)], a._cfg.skip_origins))

    assert len(blob.outbox) == 1
    assert con.acked == []
    assert a._batcher.pop_all() == []
    assert ("audio_bursts_owa", b"1-0") in a._outbox_retry


def test_intake_persists_before_ack_and_failed_write_stays_pending():
    blob = FakeBlob(fail_seq={1})                 # seq 1's outbox write fails
    con = FakeConsumer()
    a = _archiver(blob, con)
    pairs = [(f"{i}-0".encode(), _burst(i)) for i in range(3)]
    skipped = asyncio.run(a._intake(pairs, a._cfg.skip_origins))
    assert skipped == []                          # outbox path acks inline, none returned
    assert len(blob.outbox) == 2                  # seq 1 was never persisted
    assert set(con.acked) == {b"0-0", b"2-0"}     # only durably-persisted bursts acked
    assert b"1-0" not in con.acked                # failed write -> left pending -> retried
    buckets = a._batcher.pop_all()
    assert sum(len(b.bursts) for b in buckets) == 2
    assert sum(len(b.outbox_names) for b in buckets) == 2   # names tracked for delete


def test_failed_write_is_retried_before_reading_another_batch():
    """A failed persist retains the full Burst and applies backpressure. Once Blob
    recovers, _read_or_retry drains that set without asking Redis for more data."""
    blob = FakeBlob(fail_seq={1})
    con = FakeConsumer()
    a = _archiver(blob, con)

    asyncio.run(a._intake([(b"1-0", _burst(1))], a._cfg.skip_origins))
    assert len(a._outbox_retry) == 1
    assert con.acked == []

    blob.fail_seq.clear()
    asyncio.run(a._read_or_retry(a._cfg.skip_origins))

    assert con.read_calls == 0                       # retry branch and read branch are exclusive
    assert a._outbox_retry == {}
    assert con.acked == [b"1-0"]
    assert len(blob.outbox) == 1
    assert sum(len(b.bursts) for b in a._batcher.pop_all()) == 1


def test_run_keeps_failed_payload_and_skips_blob_housekeeping(monkeypatch):
    """A Blob outage must not let flush/reconcile crash away the retry map."""
    monkeypatch.setattr("archiver.main._OUTBOX_RETRY_SECONDS", 0.001)
    async def scenario():
        blob = FakeBlob(fail_seq={1})
        con = FakeConsumer()
        con.read = AsyncMock(return_value=[(b"1-0", _burst(1))])
        a = _archiver(blob, con)
        a._recover_outbox = AsyncMock()
        a._reclaim = AsyncMock()
        a._flush = AsyncMock(side_effect=AssertionError("flush ran during retry"))
        a._reconcile_outbox = AsyncMock(
            side_effect=AssertionError("reconcile ran during retry")
        )
        stop = asyncio.Event()
        task = asyncio.create_task(a.run(stop))
        for _ in range(100):
            if a._outbox_retry:
                break
            await asyncio.sleep(0)
        assert list(a._outbox_retry) == [("audio_bursts", b"1-0")]
        stop.set()
        await asyncio.sleep(0)
        assert not task.done()                         # fail-stop during Blob outage
        blob.fail_seq.clear()                          # persistence recovers during drain
        await task
        a._flush.assert_not_awaited()
        a._reconcile_outbox.assert_not_awaited()
        assert a._outbox_retry == {}
        assert con.acked == [b"1-0"]

    asyncio.run(scenario())


def test_mixed_retry_survives_ack_failure_during_shutdown(monkeypatch):
    """ACK failure for a success must not unwind while another payload is sole-copy."""
    monkeypatch.setattr("archiver.main._OUTBOX_RETRY_SECONDS", 0.001)

    class AckOnceConsumer(FakeConsumer):
        def __init__(self):
            super().__init__()
            self.ack_calls = 0

        async def ack(self, ids, stream_key=""):
            self.ack_calls += 1
            if self.ack_calls == 1:
                raise RuntimeError("temporary Redis ACK failure")
            await super().ack(ids, stream_key)

    async def scenario():
        blob = FakeBlob(fail_seq={2})
        con = AckOnceConsumer()
        con.read = AsyncMock(return_value=[
            (b"1-0", _burst(1)), (b"2-0", _burst(2)),
        ])
        a = _archiver(blob, con)
        a._recover_outbox = AsyncMock()
        a._reclaim = AsyncMock()
        a._flush = AsyncMock()
        a._reconcile_outbox = AsyncMock()
        stop = asyncio.Event()
        task = asyncio.create_task(a.run(stop))

        for _ in range(100):
            if a._outbox_retry and con.ack_calls:
                break
            await asyncio.sleep(0)
        # seq 1 reached Blob but its ACK failed; seq 2 failed Blob. Both full
        # payloads remain fail-stop until the respective intake step completes.
        assert list(a._outbox_retry) == [
            ("audio_bursts", b"1-0"),
            ("audio_bursts", b"2-0"),
        ]
        assert not task.done()                         # ACK exception was contained
        stop.set()
        blob.fail_seq.clear()
        await task

        assert a._outbox_retry == {}
        assert b"2-0" in con.acked
        assert any("1-0" in name for name in blob.outbox)
        assert any("2-0" in name for name in blob.outbox)

    asyncio.run(scenario())


def test_startup_outbox_listing_failure_retries_without_crash_loop():
    async def scenario():
        a = _archiver(FakeBlob(), FakeConsumer())
        stop = asyncio.Event()
        attempts = 0

        async def recover():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("temporary LIST outage")
            stop.set()

        a._recover_outbox = recover
        a._reclaim = AsyncMock()
        a._flush = AsyncMock()
        a._reconcile_outbox = AsyncMock()

        await a.run(stop)

        assert attempts == 2

    asyncio.run(scenario())


def test_outbox_mode_uses_short_periodic_reclaim_policy():
    a = _archiver(FakeBlob(), FakeConsumer())
    assert a._periodic_reclaim_policy() == (60_000, 60.0)

    a._outbox = False
    idle_ms, interval_s = a._periodic_reclaim_policy()
    expected_idle_ms = (a._cfg.batch.max_open_seconds + 600) * 1000
    assert idle_ms == expected_idle_ms               # legacy still protects open hour buckets
    assert interval_s == 300.0


def test_reclaim_marks_an_explicitly_vetted_main_ring_as_voice_bypass():
    class MainBypassConsumer(FakeConsumer):
        def __init__(self):
            super().__init__()
            self.reclaim_kwargs = None

        async def reclaim_orphans(self, **kwargs):
            self.reclaim_kwargs = kwargs
            return [], 0, []

    cfg = _cfg()
    cfg.redis.main_bypass_voice = True
    con = MainBypassConsumer()
    a = _archiver(FakeBlob(), con, cfg)

    asyncio.run(a._reclaim(a._cfg.skip_origins, min_idle_ms=60_000))

    assert con.reclaim_kwargs["stream_key"] is None
    assert con.reclaim_kwargs["bypass"] is True


def test_trimmed_pending_ref_acked_only_with_matching_durable_outbox(caplog):
    class ReclaimConsumer(FakeConsumer):
        async def reclaim_orphans(self, **_kwargs):
            return [], 2, [b"durable-0", b"lost-0"]

    blob = FakeBlob()
    blob.write_outbox(
        origin="prod", device_id="DEV", seq=1, captured_ms=1000,
        msg_id="durable-0", flac=b"audio", sample_rate=8000, site="S",
        codec="flac", bypass_voice=False, src_stream="audio_bursts",
    )
    con = ReclaimConsumer()
    a = _archiver(blob, con)

    asyncio.run(a._reclaim(a._cfg.skip_origins, min_idle_ms=60_000))

    assert con.acked == [b"durable-0"]
    assert b"lost-0" not in con.acked
    assert "leaving them unacked" in caplog.text


def test_intake_skip_origin_acked_without_outbox_write():
    blob = FakeBlob()
    con = FakeConsumer()
    a = _archiver(blob, con)
    skipped = asyncio.run(a._intake([(b"9-0", _burst(9, origin="sim"))], a._cfg.skip_origins))
    assert skipped == []
    assert con.acked == [b"9-0"]                   # sim is acked-and-dropped ...
    assert blob.outbox == {}                       # ... never written to the outbox
    assert a._batcher.pop_all() == []              # ... and never bucketed


def test_recover_rebuckets_uncompacted_outbox_after_crash():
    blob = FakeBlob()
    a = _archiver(blob, FakeConsumer())
    asyncio.run(a._intake([(f"{i}-0".encode(), _burst(i)) for i in range(3)],
                          a._cfg.skip_origins))
    assert len(blob.outbox) == 3
    a._batcher.pop_all()                            # crash: in-RAM buckets lost, outbox intact
    a2 = _archiver(blob, FakeConsumer())            # fresh process, same durable outbox
    asyncio.run(a2._recover_outbox())
    rb = a2._batcher.pop_all()
    assert sum(len(b.bursts) for b in rb) == 3      # every un-compacted burst re-bucketed
    assert sum(len(b.outbox_names) for b in rb) == 3


def test_intake_and_recovery_preserve_exact_sample_timeline():
    blob = FakeBlob()
    burst = _burst(1)
    burst.epoch_start_sample = burst.captured_ms * 8
    burst.timebase_hz = 8_000
    a = _archiver(blob, FakeConsumer())

    asyncio.run(a._intake([(b"1-0", burst)], a._cfg.skip_origins))

    (record,) = blob.outbox.values()
    assert record["epoch_start_sample"] == burst.epoch_start_sample
    assert record["timebase_hz"] == burst.timebase_hz
    a._batcher.pop_all()
    asyncio.run(a._recover_outbox())
    (bucket,) = a._batcher.pop_all()
    assert bucket.bursts[0].epoch_start_sample == burst.epoch_start_sample
    assert bucket.bursts[0].timebase_hz == burst.timebase_hz


def test_recovered_semantic_outbox_keeps_sources_operational_only():
    blob = FakeBlob()
    source_a = hashlib.sha256(b"source-a").hexdigest()
    source_b = hashlib.sha256(b"source-b").hexdigest()
    interval_key = hashlib.sha256(b"interval").hexdigest()
    pcm = b"\x01\x00" * 8
    digest = hashlib.sha256(pcm).hexdigest()
    burst_id = hashlib.sha256(f"{interval_key}|{digest}".encode()).hexdigest()
    name = blob.write_outbox(
        origin="prod", device_id="DEV", seq=1, captured_ms=1_000,
        msg_id="1-0", flac=pcm, sample_rate=8_000, site="S",
        codec="pcm16", bypass_voice=True, src_stream="audio_bursts_owa",
        source_id=source_a, interval_key=interval_key,
        pcm_sha256=digest, burst_id=burst_id,
        epoch_start_sample=8_000, timebase_hz=8_000,
    )
    blob.outbox[name]["source_ids"] = f"{source_a},{source_b}"
    a = _archiver(blob, FakeConsumer())

    asyncio.run(a._recover_outbox())
    (bucket,) = a._batcher.pop_all()
    assert set(bucket.bursts[0].source_ids) == {source_a, source_b}
    assert bucket.bursts[0].epoch_start_sample == 8_000
    assert bucket.bursts[0].timebase_hz == 8_000
    _flac, manifest = package(bucket)

    assert set(manifest["bursts"][0]) == {
        "seq", "captured_ms", "samples", "flac_bytes",
    }
    assert "source_id" not in manifest
    assert "source_ids" not in manifest


def test_recover_forces_bypass_for_legacy_owa_outbox_metadata():
    cfg = _cfg()
    cfg.redis.stream_key = "audio_bursts_owa"
    cfg.redis.main_bypass_voice = True
    blob = FakeBlob()
    blob.write_outbox(
        origin="prod", device_id="OWA-1", seq=1, captured_ms=1000,
        msg_id="1-0", flac=b"audio", sample_rate=8000, site="Honolulu",
        codec="flac", bypass_voice=False, src_stream="audio_bursts_owa",
    )
    a = _archiver(blob, FakeConsumer(), cfg)

    asyncio.run(a._recover_outbox())

    (bucket,) = a._batcher.pop_all()
    assert bucket.bypass_voice is True
    assert bucket.bursts[0].bypass_voice is True


def test_persist_fanout_is_concurrency_bounded():
    """The outbox gather must not exceed OUTBOX_WRITE_CONCURRENCY in-flight writes
    (else it stampedes the blob client's connection pool). Instrument the fake to
    record peak concurrency across the real to_thread worker threads."""
    import threading
    import time

    cfg = _cfg()
    cfg.outbox_write_concurrency = 3
    blob = FakeBlob()
    lock = threading.Lock()
    state = {"cur": 0, "max": 0}
    inner = blob.write_outbox

    def tracked(**kw):
        with lock:
            state["cur"] += 1
            state["max"] = max(state["max"], state["cur"])
        time.sleep(0.02)                      # hold the slot so overlap is observable
        try:
            return inner(**kw)
        finally:
            with lock:
                state["cur"] -= 1

    blob.write_outbox = tracked
    a = _archiver(blob, FakeConsumer(), cfg)
    pairs = [(f"{i}-0".encode(), _burst(i)) for i in range(20)]
    asyncio.run(a._intake(pairs, a._cfg.skip_origins))
    assert len(blob.outbox) == 20             # all still persisted
    assert state["max"] <= 3                   # never more than the configured bound in flight


def test_finalize_deletes_outbox_blobs_on_archive():
    blob = FakeBlob()
    con = FakeConsumer()
    a = _archiver(blob, con)
    asyncio.run(a._intake([(f"{i}-0".encode(), _burst(i)) for i in range(2)],
                          a._cfg.skip_origins))
    (bucket,) = a._batcher.pop_all()
    assert len(blob.outbox) == 2
    asyncio.run(a._finalize(bucket))                # hour archived -> drop its outbox
    assert blob.outbox == {}                         # transient blobs cleaned up
    assert con.acked == [b"0-0", b"1-0"]             # acked already at intake, not re-acked here


def test_failed_hour_commit_keeps_outbox_copy():
    """Only a successful hourly commit may authorize outbox deletion."""
    class FailingCommitBlob(FakeBlob):
        def commit_hour(self, **_kwargs):
            raise RuntimeError("hour commit failed")

    blob = FailingCommitBlob()
    a = _archiver(blob, FakeConsumer())
    burst = _burst(1, src_stream="audio_bursts_owa")
    burst.codec = "pcm16"
    burst.flac = b"\x00\x00" * 8
    burst.bypass_voice = True
    asyncio.run(a._intake([(b"1-0", burst)], a._cfg.skip_origins))
    (bucket,) = a._batcher.pop_all()

    asyncio.run(a._flush([bucket]))

    assert len(blob.outbox) == 1                     # still the durable recovery copy


def test_missing_voice_verdict_keeps_durable_outbox_and_skips_publication(caplog):
    """An expired side-channel key is missing proof, not proof of voice.

    The live failure held a conflicted hour until its verdict TTL elapsed, then
    classified every unknown burst as voice and deleted the durable outbox. A
    fail-closed flush must instead leave the outbox intact for reconciliation.
    """
    blob = FakeBlob()
    consumer = FakeConsumer()                       # no verdict for b"1-0"
    archiver = _archiver(blob, consumer)
    archiver._publisher.publish_hour = Mock(
        side_effect=AssertionError("unknown verdict reached publication")
    )
    archiver._finalize = AsyncMock()
    asyncio.run(archiver._intake(
        [(b"1-0", _burst(1))], archiver._cfg.skip_origins,
    ))
    (bucket,) = archiver._batcher.pop_all()

    asyncio.run(archiver._flush([bucket]))

    assert len(blob.outbox) == 1
    archiver._publisher.publish_hour.assert_not_called()
    archiver._finalize.assert_not_awaited()
    assert "durable input retained for retry" in caplog.text


def test_explicit_voice_fail_open_still_archives_missing_verdict():
    blob = FakeBlob()
    consumer = FakeConsumer()
    cfg = _cfg()
    cfg.batch.voice_fail_closed = False
    archiver = _archiver(blob, consumer, cfg)
    archiver._publisher.publish_hour = Mock(return_value=type("Commit", (), {
        "flac": b"kept", "manifest": {"sensor_info": {}},
    })())
    archiver._finalize = AsyncMock()
    asyncio.run(archiver._intake(
        [(b"1-0", _burst(1))], archiver._cfg.skip_origins,
    ))
    (bucket,) = archiver._batcher.pop_all()

    asyncio.run(archiver._flush([bucket]))

    archiver._publisher.publish_hour.assert_called_once()
    archiver._finalize.assert_awaited_once()


def test_publication_failure_isolated_without_starving_other_hours():
    class Publisher:
        def __init__(self):
            self.calls = []

        def publish_hour(self, bucket):
            self.calls.append(bucket.device_id)
            if bucket.device_id == "CONFLICT":
                raise RuntimeError("catalog unavailable")
            return type("Commit", (), {
                "flac": b"ok", "manifest": {"sensor_info": {}},
            })()

    a = _archiver(FakeBlob(), FakeConsumer())
    publisher = Publisher()
    a._publisher = publisher
    a._finalize = AsyncMock()
    for device in ("CONFLICT", "HEALTHY"):
        burst = _burst(1, src_stream="audio_bursts_owa")
        burst.device_id = device
        burst.bypass_voice = True
        a._batcher.add(burst, f"{device}-0".encode())
    buckets = a._batcher.pop_all()

    asyncio.run(a._flush(buckets))

    assert publisher.calls == ["CONFLICT", "HEALTHY"]
    assert a._finalize.await_count == 1
    assert a._finalize.await_args.args[0].device_id == "HEALTHY"


def test_intake_and_recovery_use_shared_partition_winner():
    class WinnerPublisher:
        def __init__(self):
            self.calls = []

        def resolve_partition_window(self, **kwargs):
            self.calls.append(kwargs)
            return 3600

    blob = FakeBlob()
    first = _archiver(blob, FakeConsumer())
    first._publisher = WinnerPublisher()
    burst = _burst(1, src_stream="audio_bursts_owa")

    asyncio.run(first._intake([(b"1-0", burst)], first._cfg.skip_origins))
    (intake_bucket,) = first._batcher.pop_all()
    assert intake_bucket.hour_key == "1970/01/01/00"
    assert first._publisher.calls[0]["proposed_window"] == 900

    restarted = _archiver(blob, FakeConsumer())
    restarted._publisher = WinnerPublisher()
    asyncio.run(restarted._recover_outbox())
    (recovered_bucket,) = restarted._batcher.pop_all()
    assert recovered_bucket.hour_key == "1970/01/01/00"
    assert restarted._publisher.calls[0]["proposed_window"] == 900


def test_mixed_layout_intake_defers_only_that_durable_outbox_burst():
    class MixedAwarePublisher:
        def resolve_partition_window(self, *, device_id, proposed_window, **_kwargs):
            if device_id == "MIXED":
                raise RuntimeError("mixed hourly and 15-minute catalog rows")
            return proposed_window

    blob = FakeBlob()
    consumer = FakeConsumer()
    archiver = _archiver(blob, consumer)
    archiver._publisher = MixedAwarePublisher()
    mixed = _burst(1, src_stream="audio_bursts_owa")
    mixed.device_id = "MIXED"
    healthy = _burst(2, src_stream="audio_bursts_owa")
    healthy.device_id = "HEALTHY"

    asyncio.run(archiver._intake(
        [(b"1-0", mixed), (b"2-0", healthy)], archiver._cfg.skip_origins
    ))

    assert set(consumer.acked) == {b"1-0", b"2-0"}
    assert archiver._outbox_retry == {}
    assert len(blob.outbox) == 2
    buckets = archiver._batcher.pop_all()
    assert [bucket.device_id for bucket in buckets] == ["HEALTHY"]


def test_reconcile_rebuckets_only_stale_blobs():
    """The periodic reconcile re-buckets outbox blobs PAST the flush horizon (the
    handoff/hard-crash orphans a startup-only recovery misses) and leaves in-flight
    blobs untouched — so it can run while the archiver is live without disturbing
    freshly-written bursts. horizon = max(window+grace, max_open) + 600."""
    cfg = _cfg()
    cfg.batch.max_open_seconds = 900                 # horizon = max(900+0, 900)+600 = 1500s
    blob = FakeBlob()
    a = _archiver(blob, FakeConsumer(), cfg)
    real_now = dt.datetime.now(dt.timezone.utc)
    blob.now = real_now - dt.timedelta(seconds=3600) # STALE: well past the 1500s horizon
    asyncio.run(a._intake([(b"old-0", _burst(1))], a._cfg.skip_origins))
    blob.now = real_now - dt.timedelta(seconds=60)   # FRESH: within the horizon
    asyncio.run(a._intake([(b"new-0", _burst(2))], a._cfg.skip_origins))
    a._batcher.pop_all()                             # drop intake buckets (simulate fresh process)
    assert len(blob.outbox) == 2

    asyncio.run(a._reconcile_outbox())
    caps = [b.captured_ms for bucket in a._batcher.pop_all() for b in bucket.bursts]
    assert caps == [_burst(1).captured_ms]           # only the stale blob was re-bucketed
