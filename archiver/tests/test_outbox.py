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

from archiver.config import Config
from archiver.main import Archiver
from archiver.packager import Burst

_EPOCH = dt.datetime(2026, 8, 8, 12, 0, 0, tzinfo=dt.timezone.utc)


class FakeBlob:
    """In-memory stand-in for BlobStore's outbox surface (write/delete/recover)."""

    def __init__(self, fail_seq=frozenset()):
        self.outbox = {}          # name -> metadata dict (carrying the flac)
        self.fail_seq = set(fail_seq)
        self.now = _EPOCH         # write-time stamp; tests move it to age blobs

    def write_outbox(self, *, origin, device_id, seq, captured_ms, msg_id, flac,
                     sample_rate, site, codec, bypass_voice, src_stream):
        if seq in self.fail_seq:
            raise RuntimeError(f"blob down (seq {seq})")
        prefix = "sim" if origin == "sim" else "prod"
        name = f"outbox/{prefix}/{device_id}/{captured_ms}_{seq}_{msg_id or 'x'}.flac"
        self.outbox[name] = dict(
            origin=origin, device_id=device_id, seq=str(seq),
            captured_ms=str(captured_ms), sample_rate=str(sample_rate),
            site=site, codec=codec, bypass_voice="1" if bypass_voice else "0",
            src_stream=src_stream, msg_id=msg_id or "", flac=flac,
            last_modified=self.now)          # stamp write time for the age filter
        return name

    def delete_outbox(self, names):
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
                msg_id=(md["msg_id"] or None), last_modified=lm)


class FakeConsumer:
    def __init__(self):
        self.acked = []

    async def ack(self, ids, stream_key=""):
        self.acked.extend(list(ids))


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
    a._consumer = consumer
    a._outbox = True
    return a


def _burst(seq, origin="prod", src_stream=""):
    return Burst(device_id="DEV", origin=origin, seq=seq,
                 captured_ms=1000 + seq * 5000, sample_rate=8000, site="S",
                 flac=b"flac" + bytes([seq % 256]), src_stream=src_stream)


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
