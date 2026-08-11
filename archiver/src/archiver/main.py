"""Archiver entrypoint.

Loop:
  1. read a batch of bursts from the Redis consumer group
  2. persist each kept burst to the durable outbox, ACK it, and bucket it
  3. keep reading while one background flush drains elapsed buckets:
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

from .batcher import Batcher, _hour_key
from .blobstore import BlobStore
from .catalog import AudioCatalog
from .config import Config
from .consumer import StreamConsumer
from .packager import Burst, HourBucket, SemanticBurstIdentityError
from .publisher import ArchivePublicationError, ArchivePublisher
from .routing import ArchiveRoute, archive_route

log = logging.getLogger("archiver")

_PARTITION_WINDOW_CACHE_MAX = 4096

_OUTBOX_RETRY_SECONDS = 1.0
_OUTBOX_RECLAIM_IDLE_MS = 60_000
_OUTBOX_RECLAIM_INTERVAL_SECONDS = 60.0
_LEGACY_RECLAIM_INTERVAL_SECONDS = 300.0


class Archiver:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = StreamConsumer(cfg)
        self._batcher = Batcher(cfg)
        self._partition_windows: dict[tuple[str, str, str], int] = {}
        self._blob = BlobStore(cfg)
        self._catalog = AudioCatalog(cfg)
        self._publisher = ArchivePublisher(cfg, self._blob, self._catalog)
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
        self._receipt_prefix = cfg.durability_receipt_prefix
        self._receipt_ttl = cfg.durability_receipt_ttl_seconds
        # A failed outbox write or post-write Redis ACK must not wait for the
        # hourly PEL sweep. Retain the complete burst and stop reading new batches
        # until both steps finish; this retries promptly and bounds memory to the
        # batch already read from Redis.
        self._outbox_retry: dict[tuple[str, bytes], tuple[bytes, Burst]] = {}
        # Slow archive-plane work is single-flight but never inline with normal
        # Redis intake. Flush, recovery, reclaim, and reconciliation share one
        # long-lived worker, so a stale outbox scan can never re-add inputs owned
        # by a detached flush. New Redis arrivals continue through
        # persist-before-ACK while the worker is occupied.
        self._work_task: asyncio.Task[None] | None = None
        self._work_wake = asyncio.Event()
        self._work_stop = asyncio.Event()
        self._reclaim_ring_cursor = 0
        self._reclaim_cycle_saturated = False
        self._reclaim_pel_cursors: dict[str, bytes | str] = {}
        self._work_turn = 0
        self._startup_recovery_pending = self._outbox

    def _archive_route(self, burst: Burst, discard_origins) -> ArchiveRoute:
        # Preserve the long-standing explicit origin discard (currently sim).
        # ``archive_mode=none`` cannot expand that set from inside a message.
        if burst.origin in discard_origins:
            return ArchiveRoute.NONE
        return archive_route(
            burst.archive_mode,
            origin=burst.origin,
            source_alias=burst.source_alias,
            source_id=burst.source_id,
            source_sha256=burst.source_sha256,
            blob_source_skip_enabled=self._cfg.blob_source_skip_enabled,
            blob_source_allowlist=self._cfg.blob_source_allowlist,
            discard_origins=discard_origins,
        )

    async def _archive_window(self, burst: Burst) -> int:
        """Resolve one immutable origin/device/clock-hour layout before batching."""

        captured_s = burst.captured_ms // 1000
        clock_start_s = (captured_s // 3600) * 3600
        clock_hour_key = _hour_key(clock_start_s, 3600)
        cache_key = (burst.origin, burst.device_id, clock_hour_key)
        cached = self._partition_windows.get(cache_key)
        if cached is not None:
            # Refresh insertion order without depending on OrderedDict; tests
            # and lightweight adapters may provide an ordinary mapping.
            self._partition_windows.pop(cache_key, None)
            self._partition_windows[cache_key] = cached
            return cached
        proposed = self._batcher.window_for(burst.captured_ms)
        winner = await asyncio.to_thread(
            self._publisher.resolve_partition_window,
            origin=burst.origin,
            device_id=burst.device_id,
            clock_hour_key=clock_hour_key,
            proposed_window=proposed,
        )
        self._partition_windows[cache_key] = winner
        while len(self._partition_windows) > _PARTITION_WINDOW_CACHE_MAX:
            del self._partition_windows[next(iter(self._partition_windows))]
        return winner

    async def start(self) -> None:
        await self._consumer.connect()
        # Blob + Cosmos SDKs are sync; connect off the event loop.
        await asyncio.to_thread(self._blob.connect)
        await asyncio.to_thread(self._catalog.connect)
        log.info(
            "archiver up: window=%ss pre_cutover_window=%ss "
            "partition_cutover_ms=%s container=%s",
            self._cfg.batch.window_seconds,
            self._cfg.batch.pre_cutover_window_seconds,
            self._cfg.batch.partition_cutover_ms,
            self._cfg.blob.container,
        )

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

    async def _apply_voice_verdicts(self, bucket: HourBucket) -> bool:
        """Populate each burst's is_voice/voice_score from the voice gate's
        side-channel (keyed by audio_bursts msg_id) just before the strip decision.
        voice_filter scores in ms while a bucket is held for the hourly window +
        grace. A missing verdict must never authorize an irreversible privacy
        discard: fail-closed retains the durable input for retry, while the explicit
        fail-open setting preserves its historical behavior and keeps the burst."""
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
                if not fail_closed:
                    b.is_voice = False
        if missing:
            log.error(
                "%s %s: %d/%d bursts had no voice verdict at flush "
                "(fail_closed=%s); %s",
                bucket.origin, f"{bucket.device_id}/{bucket.hour_key}",
                missing, len(bucket.bursts), fail_closed,
                (
                    "durable input retained for retry"
                    if fail_closed
                    else "explicit fail-open keeps unscored audio"
                ),
            )
        return not (missing and fail_closed)

    async def _flush(self, buckets: list[HourBucket]) -> None:
        """Publish every due bucket CONCURRENTLY.

        Buckets are distinct device-window objects, so nothing is shared between
        them. Flushing them one at a time let a single slow or conflicted
        device-hour hold up every other station's archive.
        """
        pending = [bucket for bucket in buckets if bucket.bursts]
        if not pending:
            return
        sem = asyncio.Semaphore(max(1, int(self._cfg.batch.flush_concurrency)))

        async def run(bucket: HourBucket) -> None:
            async with sem:
                await self._flush_bucket(bucket)

        for bucket, outcome in zip(pending, await asyncio.gather(
                *(run(b) for b in pending), return_exceptions=True)):
            if isinstance(outcome, Exception):  # noqa: BLE001 -- isolate device-hours
                # Voice lookup, finalization, or another outer collaborator may
                # fail outside the publication boundary below. Preserve its
                # outbox/PEL input and continue every unrelated device-hour.
                log.error(
                    "archive flush failed for %s %s: %s; durable input retained",
                    bucket.origin,
                    f"{bucket.device_id}/{bucket.hour_key}",
                    outcome,
                    exc_info=outcome,
                )

    def _claim_key(self, bucket: HourBucket) -> str:
        return f"{bucket.origin}:{bucket.device_id}:{bucket.hour_key}:{bucket.src_stream}"

    async def _flush_bucket(self, bucket: HourBucket) -> None:
        """Publish one bucket, unless a peer replica already owns that window.

        Publishing anyway would be SAFE -- the blob hour-lease serialises writers
        and the merge de-duplicates -- but it repeats the whole encode and then
        queues on that lease. Skipping leaves the bucket to the owner; anything it
        fails to finish is re-bucketed by outbox reconciliation.
        """
        if not bucket.bursts:
            return
        claiming = self._cfg.batch.window_claim_enabled and hasattr(
            self._consumer, "claim_window")
        if claiming and not await self._consumer.claim_window(
                self._claim_key(bucket), self._cfg.batch.window_claim_seconds):
            log.info(
                "skipped %s %s: device-window owned by another replica",
                bucket.origin, f"{bucket.device_id}/{bucket.hour_key}")
            return
        try:
            await self._publish_bucket(bucket)
        finally:
            if claiming:
                await self._consumer.release_window(self._claim_key(bucket))

    async def _publish_bucket(self, bucket: HourBucket) -> None:
        if not bucket.bursts:
            return
        # Pre-vetted segment buckets (edge-detection event audio) skip ALL
        # voice logic — it is already-detected drone audio, never a PII
        # candidate, so it's archived verbatim and acked to the segments ring.
        stripped = 0
        if not bucket.bypass_voice:
            if not await self._apply_voice_verdicts(bucket):
                # The bucket has already been removed from the in-memory due set,
                # but every burst remains in the durable outbox (or Redis PEL in
                # legacy mode). Periodic reconciliation re-buckets it.
                return
            stripped = await asyncio.to_thread(self._strip_voice, bucket)
        if not bucket.bursts:
            # Whole bucket was voice with no detection — nothing to archive, but
            # still finalize (ack / drop outbox) so entries do not redeliver.
            await self._finalize(bucket)
            log.info(
                "flushed %s %s: 0 kept, %d voice stripped (acked %d)",
                bucket.origin,
                f"{bucket.device_id}/{bucket.hour_key}",
                stripped,
                len(bucket.msg_ids),
            )
            return
        # Both Redis and durable-Blob adapters call this exact publication
        # boundary. It owns packaging, schema-v2 lease/CAS commit, SoH shape,
        # catalog fencing, and enrollment; adapter cleanup stays below.
        try:
            commit = await asyncio.to_thread(self._publisher.publish_hour, bucket)
        except SemanticBurstIdentityError as exc:
            # This bucket can NEVER publish: the producer's own burst identities
            # conflict, and no retry changes that. Retaining the outbox made the
            # periodic reconciler re-bucket the same bursts forever, and that loop
            # starved every healthy device of flush passes. Move the audio to
            # quarantine (copy-then-delete: nothing is lost, it stays recoverable)
            # so it leaves the retry path for good.
            log.critical(
                "archive semantic conflict for %s %s: %s; quarantining outbox",
                bucket.origin,
                f"{bucket.device_id}/{bucket.hour_key}",
                exc,
            )
            await self._quarantine(bucket, f"semantic conflict: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 -- isolate durable device-hours
            log.error(
                "archive publication failed for %s %s: %s; durable input retained",
                bucket.origin,
                f"{bucket.device_id}/{bucket.hour_key}",
                exc,
                exc_info=True,
            )
            return
        flac, manifest = commit.flac, commit.manifest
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

    async def _archive_work_loop(
        self, skip, periodic_idle_ms: int, reclaim_interval: float
    ) -> None:
        """Serialize slow archive work while foreground Redis intake continues.

        Deadline checks, rather than empty Redis polls, guarantee maintenance
        liveness under a permanent backlog. Recovery/reconciliation and flushes
        cannot overlap, so a scan never re-buckets a flush's detached outbox
        inputs. The Event only coalesces prompt checks; it is not a work queue.
        """

        loop = asyncio.get_running_loop()
        now = loop.time()
        next_flush = now
        next_reclaim = now + reclaim_interval
        next_reconcile = now + self._reconcile_interval
        next_recovery = now

        while not self._work_stop.is_set():
            if self._outbox_retry:
                # The retry map can be the only full payload after Redis trim.
                # Do not begin another Blob operation until foreground durability
                # recovery has finished; an already-running finite operation is
                # allowed to complete before this boundary is observed.
                self._work_wake.clear()
                try:
                    await asyncio.wait_for(
                        self._work_wake.wait(), timeout=_OUTBOX_RETRY_SECONDS
                    )
                except asyncio.TimeoutError:
                    pass
                continue
            now = loop.time()
            if self._startup_recovery_pending and now >= next_recovery:
                try:
                    await self._recover_outbox()
                except Exception as exc:
                    log.warning("startup outbox recovery retry failed: %s", exc)
                    next_recovery = loop.time() + _OUTBOX_RETRY_SECONDS
                else:
                    self._startup_recovery_pending = False
                    next_reconcile = loop.time() + self._reconcile_interval
                continue

            due = {
                "flush": now >= next_flush,
                "reconcile": (
                    self._outbox
                    and not self._startup_recovery_pending
                    and now >= next_reconcile
                ),
                "reclaim": now >= next_reclaim,
            }
            work_order = ("flush", "reconcile", "reclaim")
            selected = None
            for offset in range(len(work_order)):
                index = (self._work_turn + offset) % len(work_order)
                if due[work_order[index]]:
                    selected = work_order[index]
                    self._work_turn = (index + 1) % len(work_order)
                    break

            if selected == "reclaim":
                try:
                    saturated = await self._reclaim(
                        skip,
                        periodic_idle_ms,
                        max_total=self._cfg.redis.batch_count,
                        one_ring=True,
                    )
                except Exception as exc:
                    log.warning("periodic pending reclaim failed (continuing): %s", exc)
                    saturated = False
                # Inspect one ring per quantum but finish the ring cycle promptly.
                # If any page hit the cap, immediately run another fair cycle;
                # otherwise return to the normal periodic cadence.
                self._reclaim_cycle_saturated = (
                    self._reclaim_cycle_saturated or saturated
                )
                cycle_complete = self._reclaim_ring_cursor == 0
                if cycle_complete:
                    drain_again = self._reclaim_cycle_saturated
                    self._reclaim_cycle_saturated = False
                    next_reclaim = (
                        loop.time()
                        if drain_again
                        else loop.time() + reclaim_interval
                    )
                else:
                    next_reclaim = loop.time()
                continue

            if selected == "reconcile":
                try:
                    await self._reconcile_outbox()
                except Exception as exc:
                    log.warning("outbox reconcile failed (continuing): %s", exc)
                next_reconcile = loop.time() + self._reconcile_interval
                continue

            if selected == "flush":
                check_started = now
                buckets = self._batcher.pop_due()
                if buckets:
                    burst_count = sum(len(bucket.bursts) for bucket in buckets)
                    log.info(
                        "background archive flush started: buckets=%d bursts=%d",
                        len(buckets),
                        burst_count,
                    )
                    try:
                        await self._flush(buckets)
                    except Exception:  # noqa: BLE001 -- outbox retains every input
                        log.exception(
                            "background archive flush failed; durable input retained"
                        )
                    else:
                        log.info(
                            "background archive flush completed: buckets=%d "
                            "bursts=%d elapsed_s=%.3f",
                            len(buckets),
                            burst_count,
                            loop.time() - check_started,
                        )
                # If a flush itself took longer than the check interval, this
                # deadline remains overdue and the next snapshot starts promptly.
                next_flush = check_started + self._cfg.batch.flush_check_seconds
                continue

            deadlines = [next_flush, next_reclaim]
            if self._startup_recovery_pending:
                deadlines.append(next_recovery)
            elif self._outbox:
                deadlines.append(next_reconcile)
            timeout = max(0.0, min(deadlines) - loop.time())
            self._work_wake.clear()
            if self._work_stop.is_set():
                break
            try:
                await asyncio.wait_for(self._work_wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def _stop_archive_worker(self) -> None:
        task = self._work_task
        if task is None:
            return
        self._work_stop.set()
        self._work_wake.set()
        try:
            await task
        except Exception:  # noqa: BLE001 -- close still drains retained input
            log.exception(
                "archive background worker stopped unexpectedly; durable input retained"
            )
        finally:
            if self._work_task is task:
                self._work_task = None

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
                if self._archive_route(burst, skip) is not ArchiveRoute.STREAM:
                    skipped.append(msg_id)  # ack + drop: never archived (e.g. sim load test)
                else:
                    try:
                        window = await self._archive_window(burst)
                    except Exception as exc:  # noqa: BLE001 -- leave this PEL row pending
                        log.error(
                            "archive layout unresolved for %s/%s: %s; Redis entry retained",
                            burst.origin,
                            burst.device_id,
                            exc,
                        )
                        continue
                    self._batcher.add(burst, msg_id, window_seconds=window)
            return skipped

        ack_by_stream: dict[str, list] = {}
        keep = []
        for msg_id, burst in pairs:
            if self._archive_route(burst, skip) is not ArchiveRoute.STREAM:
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
                    bypass_voice=burst.bypass_voice, src_stream=burst.src_stream,
                    source_id=burst.source_id, interval_key=burst.interval_key,
                    pcm_sha256=burst.pcm_sha256, burst_id=burst.burst_id,
                    epoch_start_sample=burst.epoch_start_sample,
                    timebase_hz=burst.timebase_hz)
            if burst.source_id and burst.burst_id:
                # The producer may delete its ZIP once every expected burst id is
                # present. Receipt publication therefore sits strictly between a
                # successful durable outbox write and XACK; any Redis error leaves
                # this entry pending and in the bounded retry set.
                await self._consumer.record_durability_receipt(
                    burst.source_id.lower(), burst.burst_id.lower(),
                    prefix=self._receipt_prefix, ttl_seconds=self._receipt_ttl,
                )
            try:
                window = await self._archive_window(burst)
            except Exception as exc:  # durable outbox owns this burst; defer layout
                return msg_id, burst, None, exc
            return msg_id, burst, window, None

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
            msg_id, burst, window, layout_error = r
            # Keep even a successfully persisted entry in the retry set until its
            # Redis ACK succeeds. Otherwise an ACK failure followed by close()
            # could commit/delete the outbox while its PEL body is later trimmed,
            # leaving a tombstone that can no longer be tied to durable audio.
            self._outbox_retry[retry_key] = (pending_msg_id, pending_burst)
            if window is None:
                log.critical(
                    "archive layout unresolved for durable outbox burst %s/%s: %s; "
                    "ACKing the durable copy and deferring compaction",
                    burst.origin,
                    burst.device_id,
                    layout_error,
                )
            else:
                self._batcher.add(burst, msg_id, window_seconds=window)
            ack_by_stream.setdefault(burst.src_stream, []).append(msg_id)
            persisted_keys_by_stream.setdefault(burst.src_stream, []).append(retry_key)

        for stream_key, ids in ack_by_stream.items():
            await self._consumer.ack(ids, stream_key=stream_key)
            for retry_key in persisted_keys_by_stream.get(stream_key, []):
                self._outbox_retry.pop(retry_key, None)
        return []

    async def _read_or_retry(self, skip) -> bool:
        """Retry or read one batch; report whether queue payload work was handled.

        The branches are deliberately exclusive: while Blob is unavailable we
        retain at most the already-read batch instead of consuming an unbounded
        amount of stream data into RAM. Successful retries are read from Redis only
        on the following loop iteration. The return value lets legacy/no-outbox
        mode defer its synchronous maintenance until a Redis poll is empty.
        """
        if self._outbox_retry:
            await self._intake(list(self._outbox_retry.values()), skip)
            return True
        pairs = await self._consumer.read()
        skipped = await self._intake(pairs, skip)
        if skipped:
            await self._consumer.ack(skipped)
        return bool(pairs)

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
        partition_window = max(
            bc.window_seconds, bc.pre_cutover_window_seconds or 0
        )
        idle_ms = (max(partition_window + bc.suppression_seconds,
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
            source_id=rec.get("source_id", ""),
            source_ids=tuple(rec.get("source_ids") or ()),
            interval_key=rec.get("interval_key", ""),
            pcm_sha256=rec.get("pcm_sha256", ""),
            burst_id=rec.get("burst_id", ""),
            epoch_start_sample=rec.get("epoch_start_sample"),
            timebase_hz=rec.get("timebase_hz"),
            bypass_voice=bypass_voice, src_stream=rec["src_stream"],
            msg_id=(rec["msg_id"].encode() if rec["msg_id"] else None),
            outbox_name=rec["name"],
        )

    async def _recover_outbox(self) -> None:
        """Startup: re-bucket any outbox burst a crash left un-compacted (audio that
        was acked but never archived). The normal flush then compacts + deletes them."""
        recs = await asyncio.to_thread(lambda: list(self._blob.recover_outbox()))
        rebucketed = 0
        for rec in recs:
            burst = self._burst_from_rec(rec)
            try:
                window = await self._archive_window(burst)
            except Exception as exc:  # noqa: BLE001 -- isolate mixed/corrupt hours
                log.error(
                    "outbox recovery deferred for %s/%s: %s; blob retained",
                    burst.origin,
                    burst.device_id,
                    exc,
                )
                continue
            self._batcher.add(
                burst,
                (rec["msg_id"].encode() if rec["msg_id"] else None),
                window_seconds=window,
            )
            rebucketed += 1
        if recs:
            log.info(
                "outbox recovery: re-bucketed %d/%d un-compacted bursts",
                rebucketed,
                len(recs),
            )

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
        partition_window = max(
            bc.window_seconds, bc.pre_cutover_window_seconds or 0
        )
        horizon = max(
            partition_window + bc.suppression_seconds, bc.max_open_seconds
        ) + 600
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=horizon)
        recs = await asyncio.to_thread(
            lambda: list(self._blob.recover_outbox(modified_before=cutoff)))
        rebucketed = 0
        for rec in recs:
            burst = self._burst_from_rec(rec)
            try:
                window = await self._archive_window(burst)
            except ArchivePublicationError as exc:
                # DETERMINISTIC: the catalog's own layout for this clock-hour is
                # unresolvable (mixed hourly + 15-minute rows), so re-reading it
                # can never yield a different answer. Retaining the blob made
                # every reconcile pass rediscover the same bursts forever -- 231
                # blobs re-failing ~1,282 times per 10 minutes, burning the flush
                # passes healthy devices need. Move it aside; the bytes survive
                # and can be replayed once the catalog rows are reconciled.
                quarantined = await asyncio.to_thread(
                    self._blob.quarantine_outbox, [rec["name"]],
                    reason=f"archive layout unresolved: {exc}")
                log.critical(
                    "outbox reconcile %s for %s/%s: %s",
                    "quarantined" if quarantined else "RETAINED (quarantine failed)",
                    burst.origin, burst.device_id, exc,
                )
                continue
            except Exception as exc:  # noqa: BLE001 -- TRANSIENT: keep retrying
                # A Cosmos blip or throttle must never cost us audio, so anything
                # that is not a settled layout verdict stays on the retry path.
                log.error(
                    "outbox reconcile deferred for %s/%s: %s; blob retained",
                    burst.origin,
                    burst.device_id,
                    exc,
                )
                continue
            self._batcher.add(
                burst,
                (rec["msg_id"].encode() if rec["msg_id"] else None),
                window_seconds=window,
            )
            rebucketed += 1
        if recs:
            log.info(
                "outbox reconcile: re-bucketed %d/%d stale un-compacted bursts "
                "(older than %ss)",
                rebucketed,
                len(recs),
                horizon,
            )

    async def _finalize(self, bucket: HourBucket) -> None:
        """After a bucket's hour is durably archived: outbox on => delete its outbox
        blobs (already acked at intake); off => ack its stream ids now."""
        if self._outbox:
            expected_sources: dict[str, set[str]] = {}
            for burst in bucket.bursts:
                if burst.outbox_name and burst.source_id:
                    expected_sources.setdefault(burst.outbox_name, set()).update(
                        source.lower() for source in (burst.source_id, *burst.source_ids)
                    )
            await asyncio.to_thread(
                self._blob.delete_outbox, bucket.outbox_names, expected_sources,
            )
            # Signal the landing zips whose audio is now durably archived. The
            # archiver has no credentials for the landing container, so it
            # publishes names and gov_receiver (which owns that container) does
            # the delete. Emitted AFTER the archive commit, so a crash here
            # leaves an undeleted zip -- wasteful, never lossy.
            if bucket.source_blobs:
                try:
                    # Await it directly: signal_archived_sources is a coroutine, so
                    # asyncio.to_thread only BUILT one and threw it away -- the RPUSH
                    # never ran and no landing zip was ever signalled for deletion.
                    await self._consumer.signal_archived_sources(bucket.source_blobs)
                except Exception:  # noqa: BLE001 - never fail a good flush on cleanup
                    log.exception("archived-source signal failed for %d source(s)",
                                  len(bucket.source_blobs))
        else:
            await self._consumer.ack(bucket.msg_ids, stream_key=bucket.src_stream)

    async def _quarantine(self, bucket: HourBucket, reason: str) -> bool:
        """Take an unpublishable bucket off the retry path without losing audio.

        The outbox blobs are MOVED to a quarantine prefix (copy, then delete) and
        the stream entries acked, so neither the reconciler nor the consumer group
        re-offers them. Returns False if nothing could be moved, so the caller
        leaves the durable input in place rather than dropping it unpreserved.
        """
        try:
            if self._outbox:
                moved = await asyncio.to_thread(
                    self._blob.quarantine_outbox, bucket.outbox_names, reason=reason)
                if bucket.outbox_names and not moved:
                    log.warning(
                        "quarantine preserved nothing for %s %s; durable input retained",
                        bucket.origin, f"{bucket.device_id}/{bucket.hour_key}")
                    return False
            await self._consumer.ack(bucket.msg_ids, stream_key=bucket.src_stream)
        except Exception as exc:  # noqa: BLE001 -- retain input and retry later
            log.warning(
                "quarantine failed for %s %s: %s; durable input retained",
                bucket.origin, f"{bucket.device_id}/{bucket.hour_key}", exc)
            return False
        log.critical(
            "quarantined %s %s: %d bursts off the retry path (%s)",
            bucket.origin, f"{bucket.device_id}/{bucket.hour_key}",
            len(bucket.bursts), reason)
        return True

    async def _reclaim(
        self,
        skip,
        min_idle_ms: int,
        *,
        max_total: int | None = None,
        one_ring: bool = False,
    ) -> bool:
        """Reclaim orphaned pending entries (the leak) and route them through the
        same skip/batch path. In legacy mode ``min_idle_ms`` must exceed how long
        a bucket legitimately holds an unacked burst. Outbox mode ACKs at intake,
        so any minute-old PEL row is already an orphan/failed persist and is safe
        to reclaim promptly. Periodic calls use one bounded ring page so this
        safety sweep cannot monopolize live intake. Returns whether the page hit
        its limit and another quantum should run promptly.

        Best-effort: a reclaim error must never take the archiver down."""
        # Sweep the main burst ring, and the segments ring too when enabled — a
        # segment-bucket crash would otherwise leak the segments group's PEL
        # (the exact failure that once grew to ~423k on audio_bursts).
        bypass = self._consumer._bypass_streams
        rings = [(None, bool(getattr(self._cfg.redis, "main_bypass_voice", False)))] + [
            (s, True) for s in bypass
        ]
        if one_ring:
            index = self._reclaim_ring_cursor % len(rings)
            self._reclaim_ring_cursor = (index + 1) % len(rings)
            rings = [rings[index]]
        saturated = False
        for stream_key, is_bypass in rings:
            if self._outbox_retry:
                log.warning(
                    "reclaim stopped: %d outbox writes require foreground retry",
                    len(self._outbox_retry),
                )
                return saturated
            reclaim_kwargs = {
                "min_idle_ms": min_idle_ms,
                "stream_key": stream_key,
                "bypass": is_bypass,
            }
            if max_total is not None:
                reclaim_kwargs["max_total"] = max_total
            cursor_key = stream_key or self._cfg.redis.stream_key
            if one_ring:
                reclaim_kwargs["start_cursor"] = self._reclaim_pel_cursors.get(
                    cursor_key, "-"
                )
                reclaim_kwargs["return_cursor"] = True
            try:
                result = await self._consumer.reclaim_orphans(**reclaim_kwargs)
            except Exception as e:  # pragma: no cover
                log.warning("reclaim failed on %s (continuing): %s", stream_key or "main", e)
                continue
            if one_ring:
                pairs, scanned, trimmed_ids, next_cursor, exhausted = result
                self._reclaim_pel_cursors[cursor_key] = next_cursor
                saturated = saturated or not exhausted
            else:
                pairs, scanned, trimmed_ids = result
                saturated = saturated or (
                    max_total is not None and scanned >= max_total
                )
            if not scanned:
                continue
            skipped = await self._intake(pairs, skip)
            if self._outbox_retry:
                log.warning(
                    "reclaim stopped after %s: %d outbox writes require "
                    "foreground retry",
                    stream_key or "main",
                    len(self._outbox_retry),
                )
                return saturated
            if skipped:
                await self._consumer.ack(skipped, stream_key=stream_key)
            durable_trimmed = await self._ack_trimmed_with_durable_outbox(
                trimmed_ids, stream_key)
            log.info("reclaimed orphaned pending (%s): scanned=%d archived=%d "
                     "dropped=%d trimmed_durable=%d trimmed_unresolved=%d",
                     stream_key or "main", scanned, len(pairs) - len(skipped), len(skipped),
                     durable_trimmed, len(trimmed_ids) - durable_trimmed)
        return saturated

    async def run(self, stop: asyncio.Event) -> None:
        last_flush_check = 0.0
        last_reclaim = 0.0
        loop = asyncio.get_running_loop()
        skip = self._cfg.skip_origins
        # Legacy mode holds entries pending through the hourly flush, so reclaim
        # must wait past that horizon. Outbox mode ACKs successful writes at intake;
        # its only pending entries are failed writes/orphans and use a short sweep.
        periodic_idle_ms, reclaim_interval = self._periodic_reclaim_policy()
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
                self._startup_recovery_pending = False
        if self._outbox:
            self._work_task = asyncio.create_task(
                self._archive_work_loop(skip, periodic_idle_ms, reclaim_interval),
                name="archiver-background-work",
            )
        # A normal SIGTERM is not allowed to discard the retry map: after Redis
        # trims the stream body it can be the only full payload. Keep retrying
        # (fail-stop) until Blob accepts it, then finish the clean shutdown.
        while not stop.is_set() or self._outbox_retry:
            try:
                handled_queue_work = await self._read_or_retry(skip)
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
            self._work_wake.set()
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

            if self._outbox:
                # The single background worker owns every flush and maintenance
                # deadline. Foreground work immediately returns to XREADGROUP.
                # Yield once so even a zero-block/mock reader cannot starve it.
                await asyncio.sleep(0)
                continue

            now = loop.time()
            if now - last_flush_check >= self._cfg.batch.flush_check_seconds:
                # Legacy mode still owns its only durable copy through the Redis
                # PEL until canonical publication, so preserve synchronous
                # backpressure rather than claiming outbox safety.
                await self._flush(self._batcher.pop_due())
                last_flush_check = now
            if handled_queue_work:
                continue
            if now - last_reclaim >= reclaim_interval:
                try:
                    await self._reclaim(skip, periodic_idle_ms)
                except Exception as exc:
                    log.warning("periodic pending reclaim failed (continuing): %s", exc)
                last_reclaim = now

    async def close(self) -> None:
        # Stop after the worker's current finite snapshot. It serializes flush
        # with recovery/reconciliation, so no detached owner remains when the
        # final pop_all() drain begins.
        await self._stop_archive_worker()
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
