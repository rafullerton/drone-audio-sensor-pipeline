"""Archiver entrypoint.

Loop:
  1. read a batch of bursts from the Redis consumer group
  2. add them to per-device hour buckets
  3. periodically flush buckets whose window has elapsed:
       package -> upload (FLAC + manifest) -> ACK the bucket's stream ids
  4. on shutdown, flush everything still open

ACK happens only after a durable upload, so a crash redelivers unflushed
bursts instead of dropping them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal

from .batcher import Batcher
from .blobstore import BlobStore
from .catalog import AudioCatalog
from .config import Config
from .consumer import StreamConsumer
from .packager import Burst, HourBucket, merge_hourly, package
from .soh import attach_soh

log = logging.getLogger("archiver")


class Archiver:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = StreamConsumer(cfg)
        self._batcher = Batcher(cfg)
        self._blob = BlobStore(cfg)
        self._catalog = AudioCatalog(cfg)
        # Durable pre-ACK outbox: when on, each read burst is persisted to blob
        # BEFORE it is acked, and a device-hour's outbox blobs are deleted once its
        # hourly FLAC is archived — so a restart before flush recovers from blob, not
        # the trimmed Redis stream. Off => legacy ack-after-flush.
        self._outbox = cfg.outbox_enabled
        # Bound the outbox persist fan-out so a batch (esp. a big startup reclaim)
        # can't stampede the blob client's connection pool. Binds to the loop on
        # first await inside run(). See _intake.
        self._persist_sem = asyncio.Semaphore(cfg.outbox_write_concurrency)
        self._reconcile_interval = cfg.outbox_reconcile_seconds

    async def start(self) -> None:
        await self._consumer.connect()
        # Blob + Cosmos SDKs are sync; connect off the event loop.
        await asyncio.to_thread(self._blob.connect)
        await asyncio.to_thread(self._catalog.connect)
        log.info(
            "archiver up: window=%ss container=%s",
            self._cfg.batch.window_seconds,
            self._cfg.blob.container,
        )

    def _enrich_soh(self, manifest: dict) -> dict:
        """Best-effort: embed the hour's SoH (a ``sensor_info`` header + every
        heartbeat under ``soh_records``) into the manifest so an archived hour is
        self-describing. Disabled (or catalog off) => manifest unchanged. Runs the
        Cosmos range read inline (sync SDK); the caller drives it via to_thread."""
        if not self._cfg.catalog.soh_embed_enabled:
            return manifest
        records = self._catalog.read_soh_window(
            manifest.get("device_id"),
            manifest.get("first_captured_ms"),
            manifest.get("last_captured_ms"),
        )
        return attach_soh(manifest, records)

    def _strip_voice(self, bucket: HourBucket) -> int:
        """Drop voice-tagged bursts that have NO confirmed detection within the
        suppression window (same device). Non-voice bursts, and voice bursts near
        a confirmed detection, are kept. Mutates bucket.bursts; msg_ids stay intact
        so every burst (kept or stripped) is still acked. Returns the strip count."""
        if not any(b.is_voice for b in bucket.bursts):
            return 0
        import bisect
        sup_ms = self._cfg.batch.suppression_seconds * 1000
        caps = [b.captured_ms for b in bucket.bursts]
        det = sorted(self._catalog.confirmed_detection_ms(
            bucket.device_id, min(caps) - sup_ms, max(caps) + sup_ms))

        def near(ms: int) -> bool:
            i = bisect.bisect_left(det, ms - sup_ms)
            return i < len(det) and det[i] <= ms + sup_ms

        kept, stripped = [], 0
        for b in bucket.bursts:
            if b.is_voice and not near(b.captured_ms):
                stripped += 1
            else:
                kept.append(b)
        bucket.bursts = kept
        return stripped

    async def _apply_voice_verdicts(self, bucket: HourBucket) -> None:
        """Populate each burst's is_voice/voice_score from the voice gate's
        side-channel (keyed by audio_bursts msg_id) just before the strip decision.
        voice_filter scores in ms while a bucket is held for the hourly window +
        grace, so the verdict is effectively always present here. A missing verdict
        means the gate was unavailable for this burst's whole lifetime: fail-closed
        marks it voice (stripped unless a detection covers it); fail-open keeps it."""
        verdicts = await self._consumer.fetch_voice_verdicts(
            [b.msg_id for b in bucket.bursts])
        fail_closed = self._cfg.batch.voice_fail_closed
        missing = 0
        for b in bucket.bursts:
            v = verdicts.get(b.msg_id)
            if v is not None:
                b.is_voice, b.voice_score = v
            else:
                missing += 1
                b.is_voice = fail_closed  # unknown -> voice (PII-safe) when fail-closed
        if missing:
            log.warning(
                "%s %s: %d/%d bursts had no voice verdict at flush (fail_closed=%s)",
                bucket.origin, f"{bucket.device_id}/{bucket.hour_key}",
                missing, len(bucket.bursts), fail_closed,
            )

    async def _flush(self, buckets: list[HourBucket]) -> None:
        for bucket in buckets:
            if not bucket.bursts:
                continue
            # Pre-vetted segment buckets (edge-detection event audio) skip ALL
            # voice logic — it is already-detected drone audio, never a PII
            # candidate, so it's archived verbatim and acked to the segments ring.
            stripped = 0
            if not bucket.bypass_voice:
                await self._apply_voice_verdicts(bucket)
                stripped = await asyncio.to_thread(self._strip_voice, bucket)
            if not bucket.bursts:
                # Whole bucket was voice with no detection — nothing to archive, but
                # still finalize (ack / drop outbox) so the entries don't redeliver.
                await self._finalize(bucket)
                log.info("flushed %s %s: 0 kept, %d voice stripped (acked %d)",
                         bucket.origin, f"{bucket.device_id}/{bucket.hour_key}",
                         stripped, len(bucket.msg_ids))
                continue
            flac, manifest = await asyncio.to_thread(package, bucket)
            # MERGE-not-overwrite: if this (device, hour) was already archived (late
            # bursts after the window closed, a device backfilling, or a restart
            # reopening the hour), fold the new bursts into the EXISTING FLAC instead
            # of clobbering it with overwrite=True — the flush-overwrite data-loss bug.
            existing = await asyncio.to_thread(
                self._blob.read_hour, origin=bucket.origin,
                device_id=bucket.device_id, hour_key=bucket.hour_key,
            )
            if existing is not None:
                ex_flac, ex_manifest = existing
                flac, manifest = await asyncio.to_thread(
                    merge_hourly, ex_flac, ex_manifest, flac, manifest, bucket.sample_rate,
                )
                log.info("merged re-flush %s %s -> flush #%s, %s bursts total",
                         bucket.origin, f"{bucket.device_id}/{bucket.hour_key}",
                         manifest.get("flush_count"), manifest.get("burst_count"))
            # Embed the sensor's SoH for this hour so the archived manifest is
            # self-describing (portable cross-cloud; survives the soh_history Cosmos
            # TTL independent of the audio). Re-queries the [first,last] window on a
            # re-flush, so a reopened hour gets the complete set. Best-effort.
            manifest = await asyncio.to_thread(self._enrich_soh, manifest)
            manifest_bytes = json.dumps(manifest, indent=2).encode()
            blob_path = await asyncio.to_thread(
                self._blob.write_hour,
                origin=bucket.origin,
                device_id=bucket.device_id,
                hour_key=bucket.hour_key,
                flac=flac,
                manifest=manifest_bytes,
                site=bucket.site,
            )
            # Index the hour in the Cosmos catalog (best-effort; the audio is
            # already durably written + about to be acked regardless).
            await asyncio.to_thread(
                self._catalog.upsert,
                manifest,
                blob_path=blob_path,
                origin=bucket.origin,
                flac_tier=self._blob.upload_tier_for(bucket.origin),
                size_bytes=len(flac),
            )
            # Auto-enroll token feeders (gov blob) as known devices on first sight.
            await asyncio.to_thread(
                self._catalog.enroll_token_device,
                bucket.device_id, bucket.origin, bucket.site,
            )
            await self._finalize(bucket)
            log.info(
                "flushed %s %s: %d bursts (%d voice stripped) -> %d B, %d SoH (acked %d)",
                bucket.origin,
                f"{bucket.device_id}/{bucket.hour_key}",
                len(bucket.bursts),
                stripped,
                len(flac),
                (manifest.get("sensor_info") or {}).get("soh_record_count", 0),
                len(bucket.msg_ids),
            )

    async def _intake(self, pairs, skip) -> list:
        """Route (msg_id, burst) pairs.

        Legacy (outbox off): skip-origins are dropped, the rest batched (acked later at
        FLUSH). Returns the skipped msg_ids for the caller to ack.

        Outbox on: skip-origins and each kept burst — AFTER the burst is durably
        persisted to the blob outbox — are acked HERE (grouped by source stream). A
        failed outbox write leaves that burst PENDING (unacked) so it is retried, never
        dropped. Returns [] (all acking done here)."""
        if not self._outbox:
            skipped = []
            for msg_id, burst in pairs:
                if burst.origin in skip:
                    skipped.append(msg_id)  # ack + drop: never archived (e.g. sim load test)
                else:
                    self._batcher.add(burst, msg_id)
            return skipped

        ack_by_stream: dict[str, list] = {}
        keep = []
        for msg_id, burst in pairs:
            if burst.origin in skip:
                ack_by_stream.setdefault(burst.src_stream, []).append(msg_id)
            else:
                keep.append((msg_id, burst))

        async def _persist(msg_id, burst):
            mid = msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)
            async with self._persist_sem:  # cap concurrent blob writes (pool-safe)
                burst.outbox_name = await asyncio.to_thread(
                    self._blob.write_outbox, origin=burst.origin, device_id=burst.device_id,
                    seq=burst.seq, captured_ms=burst.captured_ms, msg_id=mid, flac=burst.flac,
                    sample_rate=burst.sample_rate, site=burst.site, codec=burst.codec,
                    bypass_voice=burst.bypass_voice, src_stream=burst.src_stream)
            return msg_id, burst

        for r in await asyncio.gather(*[_persist(m, b) for m, b in keep],
                                      return_exceptions=True):
            if isinstance(r, Exception):
                log.warning("outbox write failed — burst left pending, will retry: %s", r)
                continue  # NOT acked -> stays in PEL -> redelivered/retried
            msg_id, burst = r
            self._batcher.add(burst, msg_id)
            ack_by_stream.setdefault(burst.src_stream, []).append(msg_id)

        for stream_key, ids in ack_by_stream.items():
            await self._consumer.ack(ids, stream_key=stream_key)
        return []

    @staticmethod
    def _burst_from_rec(rec) -> Burst:
        return Burst(
            device_id=rec["device_id"], origin=rec["origin"], seq=rec["seq"],
            captured_ms=rec["captured_ms"], sample_rate=rec["sample_rate"],
            site=rec["site"], flac=rec["flac"], codec=rec["codec"],
            bypass_voice=rec["bypass_voice"], src_stream=rec["src_stream"],
            msg_id=(rec["msg_id"].encode() if rec["msg_id"] else None),
            outbox_name=rec["name"],
        )

    async def _recover_outbox(self) -> None:
        """Startup: re-bucket any outbox burst a crash left un-compacted (audio that
        was acked but never archived). The normal flush then compacts + deletes them."""
        recs = await asyncio.to_thread(lambda: list(self._blob.recover_outbox()))
        for rec in recs:
            self._batcher.add(self._burst_from_rec(rec),
                              (rec["msg_id"].encode() if rec["msg_id"] else None))
        if recs:
            log.info("outbox recovery: re-bucketed %d un-compacted bursts", len(recs))

    async def _reconcile_outbox(self) -> None:
        """Periodic: re-bucket outbox blobs older than a full flush horizon that are
        still un-compacted. A one-shot startup recovery misses orphans written during
        a revision handoff (the outgoing replica writes+acks a blob then dies before
        flush; its bytes land after the incoming replica's one-time recovery snapshot,
        and it's already acked so never re-read) — and, without a sweep, those pile up.
        Re-bucketing an already-archived burst is a safe no-op (package/merge dedup by
        (captured_ms, seq)) that still DELETES its outbox blob on flush; a genuinely
        unflushed one gets archived. The age cutoff means only stale blobs are touched,
        so in-flight ones are never disturbed or re-downloaded."""
        import datetime as dt
        bc = self._cfg.batch
        horizon = max(bc.window_seconds + bc.suppression_seconds, bc.max_open_seconds) + 600
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=horizon)
        recs = await asyncio.to_thread(
            lambda: list(self._blob.recover_outbox(modified_before=cutoff)))
        for rec in recs:
            self._batcher.add(self._burst_from_rec(rec),
                              (rec["msg_id"].encode() if rec["msg_id"] else None))
        if recs:
            log.info("outbox reconcile: re-bucketed %d stale un-compacted bursts "
                     "(older than %ss)", len(recs), horizon)

    async def _finalize(self, bucket: HourBucket) -> None:
        """After a bucket's hour is durably archived: outbox on => delete its outbox
        blobs (already acked at intake); off => ack its stream ids now."""
        if self._outbox:
            await asyncio.to_thread(self._blob.delete_outbox, bucket.outbox_names)
        else:
            await self._consumer.ack(bucket.msg_ids, stream_key=bucket.src_stream)

    async def _reclaim(self, skip, min_idle_ms: int) -> None:
        """Reclaim orphaned pending entries (the leak) and route them through the
        same skip/batch path. On the periodic sweep ``min_idle_ms`` must exceed
        how long a bucket can legitimately hold a burst (window + grace), or it
        re-delivers a live bucket's own still-pending bursts and re-archives them.
        Best-effort: a reclaim error must never take the archiver down."""
        # Sweep the main burst ring, and the segments ring too when enabled — a
        # segment-bucket crash would otherwise leak the segments group's PEL
        # (the exact failure that once grew to ~423k on audio_bursts).
        bypass = self._consumer._bypass_streams
        rings = [(None, False)] + [(s, True) for s in bypass]
        for stream_key, is_bypass in rings:
            try:
                pairs, scanned = await self._consumer.reclaim_orphans(
                    min_idle_ms=min_idle_ms, stream_key=stream_key, bypass=is_bypass)
            except Exception as e:  # pragma: no cover
                log.warning("reclaim failed on %s (continuing): %s", stream_key or "main", e)
                continue
            if not scanned:
                continue
            skipped = await self._intake(pairs, skip)
            if skipped:
                await self._consumer.ack(skipped, stream_key=stream_key)
            log.info("reclaimed orphaned pending (%s): scanned=%d archived=%d dropped=%d",
                     stream_key or "main", scanned, len(pairs) - len(skipped), len(skipped))

    async def run(self, stop: asyncio.Event) -> None:
        last_flush_check = 0.0
        last_reclaim = 0.0
        last_reconcile = 0.0
        loop = asyncio.get_running_loop()
        skip = self._cfg.skip_origins
        # A burst stays pending until its hour bucket flushes (window + grace, or
        # the max-open cap). The periodic reclaim must only touch entries idle
        # longer than that, or it re-delivers a live bucket's own bursts. Startup
        # has no open buckets, so it can drain the prior-run PEL leak aggressively.
        bc = self._cfg.batch
        periodic_idle_ms = (max(bc.window_seconds + bc.suppression_seconds,
                                bc.max_open_seconds) + 600) * 1000
        if self._outbox:
            await self._recover_outbox()   # re-bucket audio a crash left un-compacted
        await self._reclaim(skip, 60_000)  # one-time drain of the prior-run PEL leak on startup
        while not stop.is_set():
            skipped = await self._intake(await self._consumer.read(), skip)
            if skipped:
                await self._consumer.ack(skipped)
            now = loop.time()
            if now - last_flush_check >= self._cfg.batch.flush_check_seconds:
                await self._flush(self._batcher.pop_due())
                last_flush_check = now
            if now - last_reclaim >= 300.0:  # periodic: catch orphans from crashes/restarts
                await self._reclaim(skip, periodic_idle_ms)
                last_reclaim = now
            if self._outbox and now - last_reconcile >= self._reconcile_interval:
                # periodic: reap outbox blobs a handoff/hard-crash left un-compacted
                await self._reconcile_outbox()
                last_reconcile = now

    async def close(self) -> None:
        log.info("draining open buckets")
        await self._flush(self._batcher.pop_all())
        await self._consumer.close()
        await asyncio.to_thread(self._blob.close)
        await asyncio.to_thread(self._catalog.close)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="archiver", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--window-seconds", type=int, help="batch window (default 3600 = 1h)")
    p.add_argument("--connection-string", help="Azure Blob / Azurite connection string")
    p.add_argument("--account-url", help="Azure Blob account URL (uses managed identity)")
    p.add_argument("--container")
    p.add_argument("--log-level", default=None)
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis.url = args.redis_url
    if args.window_seconds is not None:
        cfg.batch.window_seconds = args.window_seconds
    if args.connection_string:
        cfg.blob.connection_string = args.connection_string
    if args.account_url:
        cfg.blob.account_url = args.account_url
    if args.container:
        cfg.blob.container = args.container
    if args.log_level:
        cfg.log_level = args.log_level


async def _amain(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # The Azure SDK logs every HTTP request/response at INFO — far too noisy.
    logging.getLogger("azure").setLevel(logging.WARNING)
    arch = Archiver(cfg)
    await arch.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await arch.run(stop)
    finally:
        await arch.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
