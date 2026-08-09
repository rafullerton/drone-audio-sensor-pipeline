"""Archiver entrypoint.

Loop:
  1. read a batch of bursts from the Redis consumer group
  2. persist each kept burst to the durable outbox, ACK it, and bucket it
  3. periodically flush buckets whose window has elapsed:
       package -> transactional hourly commit -> delete committed outbox copies
  4. on shutdown, flush everything still open

ACK happens only after a durable outbox write. A crash before the hourly commit
recovers from Blob rather than depending on the MAXLEN-trimmed Redis body.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .batcher import Batcher
from .blobstore import BlobStore
from .catalog import AudioCatalog
from .config import Config
from .consumer import StreamConsumer
from .packager import Burst, HourBucket, package
from .soh import attach_soh

log = logging.getLogger("archiver")

_OUTBOX_RETRY_SECONDS = 1.0
_OUTBOX_RECLAIM_IDLE_MS = 60_000
_OUTBOX_RECLAIM_INTERVAL_SECONDS = 60.0
_LEGACY_RECLAIM_INTERVAL_SECONDS = 300.0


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
        # A failed outbox write or post-write Redis ACK must not wait for the
        # hourly PEL sweep. Retain the complete burst and stop reading new batches
        # until both steps finish; this retries promptly and bounds memory to the
        # batch already read from Redis.
        self._outbox_retry: dict[tuple[str, bytes], tuple[bytes, Burst]] = {}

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
            # The blob store holds a renewable per-hour lease across read + merge +
            # SoH enrichment + publication.  Its immutable FLAC revision is made
            # visible by one conditional manifest-pointer write, so overlapping
            # Container App revisions cannot last-writer-wins an hour and a retry
            # after a partial write cannot concatenate the same burst twice.
            def _index_committed(commit) -> None:
                # This observer runs inside BlobStore's per-hour lease. If two
                # replicas overlap, their stable Cosmos row therefore advances in
                # the same order as the manifest pointer instead of an older,
                # slower completion overwriting the newer union revision.
                transaction_id = (
                    (commit.manifest.get("_archive_commit") or {}).get("transaction_id")
                )

                def _still_current() -> bool:
                    return bool(transaction_id) and self._blob.is_current_commit(
                        origin=bucket.origin,
                        device_id=bucket.device_id,
                        hour_key=bucket.hour_key,
                        transaction_id=transaction_id,
                    )

                self._catalog.upsert(
                    commit.manifest,
                    blob_path=commit.blob_path,
                    catalog_id_path=commit.catalog_id_path,
                    origin=bucket.origin,
                    flac_tier=self._blob.upload_tier_for(bucket.origin),
                    size_bytes=len(commit.flac),
                    is_current=_still_current,
                )

            commit = await asyncio.to_thread(
                self._blob.commit_hour,
                origin=bucket.origin,
                device_id=bucket.device_id,
                hour_key=bucket.hour_key,
                flac=flac,
                manifest=manifest,
                site=bucket.site,
                enrich=self._enrich_soh,
                on_committed=_index_committed,
            )
            flac, manifest = commit.flac, commit.manifest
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
        failed outbox write or ACK leaves that burst PENDING and stores the full
        Burst in the bounded retry set. The run loop retries that set before reading
        another batch, so it never waits for the hourly orphan sweep or depends on
        the ring retaining the payload. Returns [] (all acking done here)."""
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

        results = await asyncio.gather(*[_persist(m, b) for m, b in keep],
                                       return_exceptions=True)
        persisted_keys_by_stream: dict[str, list[tuple[str, bytes]]] = {}
        for (pending_msg_id, pending_burst), r in zip(keep, results):
            retry_mid = (pending_msg_id if isinstance(pending_msg_id, bytes)
                         else str(pending_msg_id).encode())
            retry_stream = pending_burst.src_stream or self._cfg.redis.stream_key
            retry_key = (retry_stream, retry_mid)
            if isinstance(r, Exception):
                self._outbox_retry[retry_key] = (pending_msg_id, pending_burst)
                log.warning("outbox write failed — burst left pending; retrying in %.1fs: %s",
                            _OUTBOX_RETRY_SECONDS, r)
                continue  # NOT acked -> stays in PEL -> redelivered/retried
            msg_id, burst = r
            # Keep even a successfully persisted entry in the retry set until its
            # Redis ACK succeeds. Otherwise an ACK failure followed by close()
            # could commit/delete the outbox while its PEL body is later trimmed,
            # leaving a tombstone that can no longer be tied to durable audio.
            self._outbox_retry[retry_key] = (pending_msg_id, pending_burst)
            self._batcher.add(burst, msg_id)
            ack_by_stream.setdefault(burst.src_stream, []).append(msg_id)
            persisted_keys_by_stream.setdefault(burst.src_stream, []).append(retry_key)

        for stream_key, ids in ack_by_stream.items():
            await self._consumer.ack(ids, stream_key=stream_key)
            for retry_key in persisted_keys_by_stream.get(stream_key, []):
                self._outbox_retry.pop(retry_key, None)
        return []

    async def _read_or_retry(self, skip) -> None:
        """Retry the bounded failed-write set, or read one new Redis batch.

        The branches are deliberately exclusive: while Blob is unavailable we
        retain at most the already-read batch instead of consuming an unbounded
        amount of stream data into RAM. Successful retries are read from Redis only
        on the following loop iteration.
        """
        if self._outbox_retry:
            await self._intake(list(self._outbox_retry.values()), skip)
            return
        skipped = await self._intake(await self._consumer.read(), skip)
        if skipped:
            await self._consumer.ack(skipped)

    async def _ack_trimmed_with_durable_outbox(
        self, msg_ids: list[bytes], stream_key: str | None,
    ) -> int:
        """ACK trimmed PEL tombstones only when their audio exists in Blob.

        Redis can retain a PEL reference after MAXLEN removes the stream entry. At
        that point XCLAIM cannot return the fields, so an ACK would erase the only
        evidence of loss. A matching, readable outbox object (same stream + msg id)
        is sufficient durable proof; unresolved tombstones intentionally stay in
        the PEL and are logged at CRITICAL severity.
        """
        if not msg_ids:
            return 0
        sk = stream_key or self._cfg.redis.stream_key
        wanted = {
            (m.decode() if isinstance(m, bytes) else str(m)): m
            for m in msg_ids
        }

        def _find_durable() -> set[str]:
            return self._blob.durable_outbox_msg_ids(
                stream_key=sk,
                msg_ids=wanted,
                default_stream=self._cfg.redis.stream_key,
            )

        durable: set[str] = set()
        if self._outbox:
            try:
                durable = await asyncio.to_thread(_find_durable)
            except Exception as e:  # fail closed: inability to prove durability => no ACK
                log.error("outbox proof lookup failed for trimmed PEL refs on %s: %s", sk, e)
        safe_ids = [wanted[mid] for mid in durable]
        if safe_ids:
            await self._consumer.ack(safe_ids, stream_key=sk)
        unresolved = [m for mid, m in wanted.items() if mid not in durable]
        if unresolved:
            log.critical(
                "DATA LOSS RISK: %d trimmed pending refs on %s have no durable outbox "
                "copy; leaving them unacked (ids=%s)",
                len(unresolved), sk,
                [m.decode(errors="replace") if isinstance(m, bytes) else str(m)
                 for m in unresolved[:20]],
            )
        return len(safe_ids)

    def _periodic_reclaim_policy(self) -> tuple[int, float]:
        """Return (minimum idle ms, sweep interval seconds) for the ACK mode."""
        if self._outbox:
            # Successful outbox writes ACK at intake, so a one-minute-old pending
            # entry is a failed persist/orphan, never a legitimate open-hour burst.
            return _OUTBOX_RECLAIM_IDLE_MS, _OUTBOX_RECLAIM_INTERVAL_SECONDS
        bc = self._cfg.batch
        idle_ms = (max(bc.window_seconds + bc.suppression_seconds,
                       bc.max_open_seconds) + 600) * 1000
        return idle_ms, _LEGACY_RECLAIM_INTERVAL_SECONDS

    def _burst_from_rec(self, rec) -> Burst:
        src_stream = rec["src_stream"] or self._cfg.redis.stream_key
        # Old OWA outbox objects predate ARCHIVER_MAIN_BYPASS_VOICE and carry
        # bypass_voice=0. Deployment routing is authoritative on recovery: Redis
        # ids are stream-local, so those objects must never join an unrelated
        # audio_bursts voice:<id> verdict during the first v2 startup.
        bypass_voice = rec["bypass_voice"] or (
            bool(getattr(self._cfg.redis, "main_bypass_voice", False))
            and src_stream == self._cfg.redis.stream_key
        )
        return Burst(
            device_id=rec["device_id"], origin=rec["origin"], seq=rec["seq"],
            captured_ms=rec["captured_ms"], sample_rate=rec["sample_rate"],
            site=rec["site"], flac=rec["flac"], codec=rec["codec"],
            bypass_voice=bypass_voice, src_stream=rec["src_stream"],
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
        same skip/batch path. In legacy mode ``min_idle_ms`` must exceed how long
        a bucket legitimately holds an unacked burst. Outbox mode ACKs at intake,
        so any minute-old PEL row is already an orphan/failed persist and is safe
        to reclaim promptly.
        Best-effort: a reclaim error must never take the archiver down."""
        # Sweep the main burst ring, and the segments ring too when enabled — a
        # segment-bucket crash would otherwise leak the segments group's PEL
        # (the exact failure that once grew to ~423k on audio_bursts).
        bypass = self._consumer._bypass_streams
        rings = [(None, bool(getattr(self._cfg.redis, "main_bypass_voice", False)))] + [
            (s, True) for s in bypass
        ]
        for stream_key, is_bypass in rings:
            try:
                pairs, scanned, trimmed_ids = await self._consumer.reclaim_orphans(
                    min_idle_ms=min_idle_ms, stream_key=stream_key, bypass=is_bypass)
            except Exception as e:  # pragma: no cover
                log.warning("reclaim failed on %s (continuing): %s", stream_key or "main", e)
                continue
            if not scanned:
                continue
            skipped = await self._intake(pairs, skip)
            if skipped:
                await self._consumer.ack(skipped, stream_key=stream_key)
            durable_trimmed = await self._ack_trimmed_with_durable_outbox(
                trimmed_ids, stream_key)
            log.info("reclaimed orphaned pending (%s): scanned=%d archived=%d "
                     "dropped=%d trimmed_durable=%d trimmed_unresolved=%d",
                     stream_key or "main", scanned, len(pairs) - len(skipped), len(skipped),
                     durable_trimmed, len(trimmed_ids) - durable_trimmed)

    async def run(self, stop: asyncio.Event) -> None:
        last_flush_check = 0.0
        last_reclaim = 0.0
        last_reconcile = 0.0
        loop = asyncio.get_running_loop()
        skip = self._cfg.skip_origins
        # Legacy mode holds entries pending through the hourly flush, so reclaim
        # must wait past that horizon. Outbox mode ACKs successful writes at intake;
        # its only pending entries are failed writes/orphans and use a short sweep.
        periodic_idle_ms, reclaim_interval = self._periodic_reclaim_policy()
        startup_recovery_pending = self._outbox
        shutdown_deferred_logged = False
        try:
            # Drain the prior-run PEL before a potentially large outbox listing.
            # This preserves failed-write payloads while Redis still has their
            # bodies. If Blob is unavailable, _intake keeps each claimed Burst in
            # _outbox_retry and the process remains alive until persistence works.
            await self._reclaim(skip, 60_000)
        except Exception as exc:  # best-effort; the periodic sweep retries it
            log.warning("startup pending reclaim failed (continuing): %s", exc)
        if self._outbox and not self._outbox_retry:
            try:
                await self._recover_outbox()  # re-bucket acked, un-compacted audio
            except Exception as exc:  # retry in-process instead of crash-looping
                log.error("startup outbox recovery failed; retrying in-process: %s", exc)
            else:
                startup_recovery_pending = False
        # A normal SIGTERM is not allowed to discard the retry map: after Redis
        # trims the stream body it can be the only full payload. Keep retrying
        # (fail-stop) until Blob accepts it, then finish the clean shutdown.
        while not stop.is_set() or self._outbox_retry:
            try:
                await self._read_or_retry(skip)
            except Exception as exc:
                if not self._outbox_retry:
                    raise
                # A mixed batch can leave some failures in the retry map even if
                # ACKing a different, successfully persisted item raises. Never
                # unwind the process while any sole full payload remains here.
                log.error("intake/ACK failed while outbox retries remain: %s", exc)
                if stop.is_set() and not shutdown_deferred_logged:
                    log.critical(
                        "shutdown deferred: %d failed outbox writes still require "
                        "durable persistence", len(self._outbox_retry)
                    )
                    shutdown_deferred_logged = True
                await asyncio.sleep(_OUTBOX_RETRY_SECONDS)
                continue
            if self._outbox_retry:
                # The retry map may be the only remaining full payload once Redis
                # trims the stream body. Do not run any other Blob-dependent work
                # that could raise and terminate this process while it is nonempty.
                if stop.is_set() and not shutdown_deferred_logged:
                    log.critical(
                        "shutdown deferred: %d failed outbox writes still require "
                        "durable persistence", len(self._outbox_retry)
                    )
                    shutdown_deferred_logged = True
                await asyncio.sleep(_OUTBOX_RETRY_SECONDS)
                continue

            if stop.is_set():
                break  # retry drain is complete; close() performs the final flush

            if startup_recovery_pending:
                try:
                    await self._recover_outbox()
                except Exception as exc:
                    log.warning("startup outbox recovery retry failed: %s", exc)
                else:
                    startup_recovery_pending = False
            now = loop.time()
            if now - last_flush_check >= self._cfg.batch.flush_check_seconds:
                await self._flush(self._batcher.pop_due())
                last_flush_check = now
            if now - last_reclaim >= reclaim_interval:
                # Periodic: catch orphans from crashes/restarts. Outbox mode uses
                # the short policy because it has no legitimate hour-long PEL rows.
                try:
                    await self._reclaim(skip, periodic_idle_ms)
                except Exception as exc:
                    log.warning("periodic pending reclaim failed (continuing): %s", exc)
                last_reclaim = now
            if self._outbox and now - last_reconcile >= self._reconcile_interval:
                # periodic: reap outbox blobs a handoff/hard-crash left un-compacted
                try:
                    await self._reconcile_outbox()
                except Exception as exc:
                    log.warning("outbox reconcile failed (continuing): %s", exc)
                last_reconcile = now

    async def close(self) -> None:
        # Defensive fail-stop for exceptions outside run()'s guarded intake. A
        # graceful close must never discard a retry payload that Redis may already
        # have trimmed. Successfully persisted-but-unacked items are safe in Blob.
        while self._outbox_retry:
            log.critical(
                "close deferred: retrying %d failed outbox writes",
                len(self._outbox_retry),
            )
            try:
                await self._intake(
                    list(self._outbox_retry.values()), self._cfg.skip_origins
                )
            except Exception as exc:
                log.error("close-time outbox retry/ACK failed: %s", exc)
            if self._outbox_retry:
                await asyncio.sleep(_OUTBOX_RETRY_SECONDS)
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
