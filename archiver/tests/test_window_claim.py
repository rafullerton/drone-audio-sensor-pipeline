"""Cross-replica coordination: concurrent flush, window ownership, quarantine.

The archiver could only run one replica, and that replica published one
device-window at a time, so a single station that could never publish held up
every other station's archive. These pin the three properties that fix it:

  * due buckets publish CONCURRENTLY (bounded, so the blob pool is not stampeded),
  * a device-window already claimed by a peer replica is skipped, not republished,
  * a bucket that can NEVER publish is moved to quarantine rather than retried
    forever -- with its audio preserved, because quarantine is a move.
"""
from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import AsyncMock

from archiver.packager import SemanticBurstConflict
from test_outbox import FakeBlob, FakeConsumer, _archiver, _burst


class ClaimingConsumer(FakeConsumer):
    """FakeConsumer plus the Redis claim primitives, backed by a plain set."""

    def __init__(self, held: set[str] | None = None):
        super().__init__()
        self.held = set(held or ())
        self.claimed: list[str] = []
        self.released: list[str] = []

    async def claim_window(self, key, ttl_seconds):
        if key in self.held:
            return False
        self.held.add(key)
        self.claimed.append(key)
        return True

    async def release_window(self, key):
        self.released.append(key)
        self.held.discard(key)


def _ok_commit():
    return type("Commit", (), {"flac": b"ok", "manifest": {"sensor_info": {}}})()


def _queue(archiver, *devices):
    for device in devices:
        burst = _burst(1, src_stream="audio_bursts_owa")
        burst.device_id = device
        burst.bypass_voice = True
        archiver._batcher.add(burst, f"{device}-0".encode())
    return archiver._batcher.pop_all()


def test_window_claimed_by_another_replica_is_skipped_not_republished():
    consumer = ClaimingConsumer()
    a = _archiver(FakeBlob(), consumer)
    published: list[str] = []

    class Publisher:
        def publish_hour(self, bucket):
            published.append(bucket.device_id)
            return _ok_commit()

    a._publisher = Publisher()
    a._finalize = AsyncMock()

    buckets = _queue(a, "OWNED", "FREE")
    owned = next(b for b in buckets if b.device_id == "OWNED")
    consumer.held.add(a._claim_key(owned))   # a peer replica is mid-flush on it

    asyncio.run(a._flush(buckets))

    assert published == ["FREE"], "must not duplicate a peer's in-flight window"
    # We never took OWNED, so we must never free the peer's claim.
    assert a._claim_key(owned) not in consumer.released


def test_claim_is_released_after_publish_so_the_next_pass_can_take_it():
    consumer = ClaimingConsumer()
    a = _archiver(FakeBlob(), consumer)

    class Publisher:
        def publish_hour(self, bucket):
            return _ok_commit()

    a._publisher = Publisher()
    a._finalize = AsyncMock()

    buckets = _queue(a, "DEV")
    key = a._claim_key(buckets[0])
    asyncio.run(a._flush(buckets))

    assert consumer.claimed == [key]
    assert consumer.released == [key]
    assert key not in consumer.held


def test_due_buckets_publish_concurrently():
    """Four buckets must be inside publish_hour AT THE SAME TIME.

    The barrier only releases once all four arrive, so a serial flush can never
    satisfy it -- it times out and the test fails. A real concurrency proof
    rather than a completion check.
    """
    a = _archiver(FakeBlob(), ClaimingConsumer())
    a._finalize = AsyncMock()
    devices = [f"DEV{i}" for i in range(4)]
    barrier = threading.Barrier(len(devices), timeout=10)
    order: list[str] = []

    class Publisher:
        def publish_hour(self, bucket):
            barrier.wait()      # BrokenBarrierError if the flush is serial
            order.append(bucket.device_id)
            return _ok_commit()

    a._publisher = Publisher()
    a._cfg.batch.flush_concurrency = len(devices)

    asyncio.run(a._flush(_queue(a, *devices)))

    assert sorted(order) == sorted(devices)


def test_flush_concurrency_is_bounded():
    """The cap is honoured, so the blob connection pool cannot be stampeded."""
    a = _archiver(FakeBlob(), ClaimingConsumer())
    a._finalize = AsyncMock()
    a._cfg.batch.flush_concurrency = 2
    live = peak = 0
    lock = threading.Lock()

    class Publisher:
        def publish_hour(self, bucket):
            nonlocal live, peak
            with lock:
                live += 1
                peak = max(peak, live)
            time.sleep(0.05)
            with lock:
                live -= 1
            return _ok_commit()

    a._publisher = Publisher()

    asyncio.run(a._flush(_queue(a, *[f"DEV{i}" for i in range(6)])))

    assert peak <= 2, f"exceeded configured flush concurrency (peak={peak})"
    assert peak > 1, "did not run concurrently at all"


def test_unpublishable_bucket_is_quarantined_and_its_audio_preserved():
    """A semantic conflict can never be retried away -- it must leave the loop.

    Retaining the outbox made the stale-outbox reconciler re-bucket the same
    bursts every few minutes, and that loop starved every healthy device.
    """
    class Publisher:
        def publish_hour(self, bucket):
            if bucket.device_id == "CONFLICT":
                raise SemanticBurstConflict("range overlap")
            return _ok_commit()

    blob = FakeBlob()
    consumer = ClaimingConsumer()
    a = _archiver(blob, consumer)
    a._publisher = Publisher()
    a._finalize = AsyncMock()

    buckets = _queue(a, "CONFLICT", "HEALTHY")
    for bucket in buckets:
        name = f"outbox/prod/{bucket.device_id}/x.flac"
        bucket.outbox_names = [name]
        blob.outbox[name] = {"device_id": bucket.device_id}

    asyncio.run(a._flush(buckets))

    # Moved off the retry path...
    assert list(blob.quarantined) == ["outbox/prod/CONFLICT/x.flac"]
    assert "outbox/prod/CONFLICT/x.flac" not in blob.outbox
    # ...but never deleted: the audio stays recoverable for reprocessing.
    assert blob.quarantined["outbox/prod/CONFLICT/x.flac"]["device_id"] == "CONFLICT"
    # The healthy device still archived normally in the same pass.
    assert a._finalize.await_count == 1
    assert a._finalize.await_args.args[0].device_id == "HEALTHY"


def test_unquarantinable_conflict_retains_input_rather_than_acking_it_away():
    class Publisher:
        def publish_hour(self, bucket):
            raise SemanticBurstConflict("range overlap")

    class BrokenBlob(FakeBlob):
        def quarantine_outbox(self, names, *, reason):
            return 0          # e.g. a blob outage: nothing was preserved

    consumer = ClaimingConsumer()
    a = _archiver(BrokenBlob(), consumer)
    a._publisher = Publisher()

    buckets = _queue(a, "CONFLICT")
    buckets[0].outbox_names = ["outbox/prod/CONFLICT/x.flac"]

    asyncio.run(a._flush(buckets))

    assert consumer.acked == [], "must not ack audio that was never preserved"


def test_blobstore_exposes_the_exact_quarantine_surface_the_flush_calls():
    """Guard against the fake drifting from the real store.

    _quarantine falls back to retaining input on ANY exception, so a renamed or
    re-signatured BlobStore method would not fail loudly -- it would quietly
    restore the livelock this path exists to prevent.
    """
    import inspect

    from archiver.blobstore import BlobStore

    sig = inspect.signature(BlobStore.quarantine_outbox)
    assert list(sig.parameters) == ["self", "names", "reason"]
    assert sig.parameters["reason"].kind is inspect.Parameter.KEYWORD_ONLY
    assert set(inspect.signature(FakeBlob.quarantine_outbox).parameters) == {
        "self", "names", "reason"}


def test_archived_landing_zips_are_actually_signalled_for_deletion():
    """The signal must REACH the consumer, not just be constructed.

    signal_archived_sources is a coroutine; calling it through asyncio.to_thread
    built a coroutine object and discarded it, so the RPUSH never ran and no
    landing zip was ever deleted -- silently, because the surrounding guard
    swallows exceptions and an un-awaited coroutine only warns.
    """
    signalled: list[list[str]] = []

    class SignallingConsumer(ClaimingConsumer):
        async def signal_archived_sources(self, names):
            signalled.append(list(names))

    class Publisher:
        def publish_hour(self, bucket):
            return _ok_commit()

    a = _archiver(FakeBlob(), SignallingConsumer())
    a._publisher = Publisher()

    buckets = _queue(a, "DEV")
    buckets[0].source_blobs = ["2026/08/11/05/DEV/GE.DEV.Scell.20260811_050000.zip"]

    asyncio.run(a._flush(buckets))

    assert signalled == [["2026/08/11/05/DEV/GE.DEV.Scell.20260811_050000.zip"]]


def _reconcile_archiver(blob, consumer, layout_error):
    """Archiver whose layout resolution always fails with `layout_error`."""
    a = _archiver(blob, consumer)

    async def boom(burst):
        raise layout_error

    a._archive_window = boom
    return a


def _one_outbox_rec(name="outbox/prod/MV12A/x.flac"):
    return {"name": name, "device_id": "MV12A", "origin": "gov", "seq": 1,
            "captured_ms": 1000, "sample_rate": 8000, "site": "S", "codec": "flac",
            "flac": b"f", "bypass_voice": True, "src_stream": "audio_bursts_owa",
            "msg_id": None, "source_id": "", "source_ids": [], "interval_key": "",
            "pcm_sha256": "", "burst_id": "", "delivery_class": "",
            "source_coverages": {}, "source_coverage_error": ""}


def test_unresolvable_layout_is_quarantined_not_retried_forever():
    """A settled layout verdict must leave the retry path.

    The catalog holding BOTH hourly and 15-minute rows for one clock-hour is a
    verdict, not a hiccup -- re-reading it returns the same answer every time.
    Retaining the blob made every reconcile pass rediscover the same bursts and
    starve healthy devices of flush passes.
    """
    from archiver.publisher import ArchivePublicationError

    blob = FakeBlob()
    blob.outbox["outbox/prod/MV12A/x.flac"] = {"device_id": "MV12A"}
    a = _reconcile_archiver(blob, ClaimingConsumer(), ArchivePublicationError(
        "audio_catalog contains mixed hourly and 15-minute layouts for "
        "gov/MV12A/2026/08/07/00"))
    a._blob.recover_outbox = lambda modified_before=None: iter([_one_outbox_rec()])

    asyncio.run(a._reconcile_outbox())

    assert list(blob.quarantined) == ["outbox/prod/MV12A/x.flac"]
    assert "outbox/prod/MV12A/x.flac" not in blob.outbox


def test_transient_layout_failure_keeps_the_blob_for_retry():
    """A Cosmos blip must NOT cost us audio -- only settled verdicts quarantine."""
    blob = FakeBlob()
    blob.outbox["outbox/prod/MV12A/x.flac"] = {"device_id": "MV12A"}
    a = _reconcile_archiver(blob, ClaimingConsumer(),
                            TimeoutError("cosmos request timed out"))
    a._blob.recover_outbox = lambda modified_before=None: iter([_one_outbox_rec()])

    asyncio.run(a._reconcile_outbox())

    assert blob.quarantined == {}, "transient fault must never quarantine"
    assert "outbox/prod/MV12A/x.flac" in blob.outbox


def test_quarantining_a_blob_a_peer_already_moved_is_success_not_failure():
    """With multiple replicas, both reconcile the same blob. The loser finds it
    already gone -- the postcondition (off the retry path) is satisfied, so it
    must report success. Reporting failure logged "quarantine failed" for audio
    that was safely preserved, which reads as data loss during an incident."""
    blob = FakeBlob()                       # outbox is EMPTY: the peer won
    assert blob.quarantine_outbox(["outbox/prod/MV12A/x.flac"], reason="race") == 1


def test_real_blobstore_counts_an_absent_blob_as_quarantined():
    """Pin the same semantics on the real store, which the fake stands in for."""
    import inspect

    from archiver.blobstore import BlobStore

    src = inspect.getsource(BlobStore.quarantine_outbox)
    assert "absent += 1" in src, "an already-gone blob must count toward the result"
    assert "return moved + absent" in src
