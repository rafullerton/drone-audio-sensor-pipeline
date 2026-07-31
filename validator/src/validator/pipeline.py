"""Validator pipeline: consume candidate -> Kilo validate -> confirm.

The validator is CPU-heavy, so validations run in a bounded thread pool (Semaphore +
to_thread); excess candidates wait rather than overwhelm the replica. Scale OUT
with more replicas (KEDA on candidate backlog) for more throughput.

Each candidate is acked only after its verdict is durably handled, so a crash
redelivers rather than dropping a candidate.
"""

from __future__ import annotations

import asyncio
import logging

from . import site_norm
from .config import Config
from .consumer import Candidate, CandidateConsumer
from .cosmos_store import CosmosDetectionStore
from .backends import build_validator, decode_flac
from .publisher import DetectionPublisher

log = logging.getLogger("validator")


class Validator:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = CandidateConsumer(cfg)
        self._publisher = DetectionPublisher(cfg)
        self._cosmos = CosmosDetectionStore(cfg)
        self._validator = build_validator(cfg)
        self._sem = asyncio.Semaphore(cfg.max_concurrency)
        self._confirmed = 0
        self._rejected = 0
        # Per-device last candidate burst (captured_ms, pcm) for the 10 s window:
        # a contiguous previous burst is prepended so GANON scores ~window_bursts
        # x 5 s instead of one 5 s candidate. Small (one 5 s int16 array/device).
        self._prev_burst: dict[str, tuple[int, "object"]] = {}
        self._reg_redis = None
        self._reg_task: asyncio.Task | None = None

    async def start(self) -> None:
        await self._consumer.connect()
        await self._publisher.connect()
        await self._cosmos.connect()
        log.info(
            "validator up: backend=%s max_concurrency=%d cosmos=%s",
            self._validator.name, self._cfg.max_concurrency, self._cfg.cosmos.enabled,
        )
        await self._publish_config()
        # Admin-created sites (Redis `sites:registry`) must stamp with the same
        # site_norm/org here as ingest + admin. Load once before consuming, then
        # refresh so a new site propagates to this long-running worker sans redeploy.
        import redis.asyncio as aioredis
        self._reg_redis = aioredis.from_url(self._cfg.redis.url, decode_responses=True)
        await self._load_site_registry(self._reg_redis)
        self._reg_task = asyncio.create_task(self._site_registry_sweep())

    async def _load_site_registry(self, client) -> None:
        """Merge admin-created `sites:registry` into the in-process site maps so a
        new site stamps with the right site_norm/org — parity with ingest + admin.
        Best-effort: on any failure the hardcoded baseline stays in force."""
        import json
        try:
            raw = await client.hgetall("sites:registry")
            sites: dict = {}
            for name, blob in (raw or {}).items():
                try:
                    sites[name] = json.loads(blob)
                except (TypeError, ValueError):
                    continue  # skip a corrupt row, keep the rest
            orgs = sorted(await client.smembers("sites:registry:orgs") or [])
            site_norm.load_site_registry(sites, orgs)
        except Exception as e:  # noqa: BLE001 — registry is additive; degrade safe
            log.warning("site registry load failed: %s", e)

    async def _site_registry_sweep(self) -> None:
        """Re-read the registry every 120s (read-only, idempotent, no lock — each
        replica keeps its own in-process copy of the shared hash)."""
        log.info("site registry watcher up (120s cadence)")
        while True:
            await asyncio.sleep(120)
            await self._load_site_registry(self._reg_redis)

    async def _publish_config(self) -> None:
        """Publish the live GANON config to Redis so the admin pipeline page can
        show the quad detector's values (issue #175). Reads the GANON detection
        config JSON directly (the de-vendored adapter isn't tracked here), keyed
        by validator name so Phantom / Specter / Kilo don't clobber each other.
        Best-effort; only the GANON path publishes."""
        import json
        import os
        import time
        gc = self._cfg.ganon_v4
        det_path = gc.detection_config if os.path.isabs(gc.detection_config) \
            else os.path.join(gc.pkg_root, gc.detection_config)
        try:
            dc = json.load(open(det_path))
        except Exception as e:  # noqa: BLE001 — non-GANON backend or missing config
            log.warning("validator config publish skipped (GANON det config: %s)", e)
            return
        summary = {
            "name": self._validator.name,
            "det_config": gc.detection_config, "bank": gc.template_bank,
            "stage1": dc.get("tp_model_stage1_threshold"),
            "stage2": dc.get("tp_model_stage2_threshold"),
            "corr_high": dc.get("high_threshold"), "corr_low": dc.get("low_threshold"),
            "threshold_mode": dc.get("threshold_mode"),
            "stop_after_first": dc.get("stop_after_first_summary_json"),
            "updated_ms": int(time.time() * 1000),
        }
        import redis.asyncio as aioredis
        r = aioredis.from_url(self._cfg.redis.url, decode_responses=True)
        try:
            await r.set(f"validator:config:{self._validator.name}", json.dumps(summary))
        except Exception as e:  # noqa: BLE001 — observability must not kill startup
            log.warning("validator config publish skipped: %s", e)
        finally:
            await r.aclose()

    async def _validate(self, cand: Candidate) -> None:
        try:
            import numpy as np
            pcm, sr = decode_flac(cand.flac)
            dev = cand.fields.get(b"device_id", b"?").decode()
            # 10 s window: prepend the device's previous CONTIGUOUS burst so GANON
            # scores ~window_bursts x 5 s. Done synchronously (no await between the
            # cache read + update) so concurrent same-device candidates can't race.
            window = pcm
            # Capture time of the window's first sample. GANON's start/end_seconds
            # are offsets into `window`, so a downstream reader (QST) needs this
            # anchor to turn them into wall-clock times. Defaults to this burst;
            # becomes the prepended burst's captured_ms when we stitch.
            window_start_ms = int(cand.fields.get(b"captured_ms", b"0") or 0)
            if self._cfg.window_bursts >= 2 and getattr(pcm, "size", 0):
                cap = window_start_ms
                prev = self._prev_burst.get(dev)
                if prev is not None:
                    pcap, ppcm = prev
                    gap = cap - pcap
                    if 0 < gap <= self._cfg.window_max_gap_ms and getattr(ppcm, "dtype", None) == pcm.dtype:
                        window = np.concatenate([ppcm, pcm])
                        window_start_ms = pcap  # window now starts at the prev burst
                self._prev_burst[dev] = (cap, pcm)
            async with self._sem:  # bound heavy validator work
                result = await asyncio.to_thread(self._validator.validate, window, sr)
            # Carry the window anchor alongside GANON's relative start/end_seconds
            # so it publishes with them (empty extra for Kilo/mock -> untouched).
            if getattr(result, "extra", None):
                result.extra["window_start_ms"] = window_start_ms
            did = cand.fields.get(b"detection_id", b"?").decode()[:8]
            # Per-candidate audio fingerprint — sr/samples/RMS surface capture
            # differences between sensors (e.g. one phone quiet, wrong rate, or
            # clipped) when a confirm/reject looks anomalous.
            import numpy as np
            x = np.asarray(pcm, dtype=np.float32)
            rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
            codec = cand.fields.get(b"codec", b"?").decode()
            aud = f"sr={sr} n={getattr(pcm, 'size', 0)} rms={rms:.0f} codec={codec}"
            if result.confirmed:
                await self._publisher.publish(candidate_fields=cand.fields, result=result)
                await self._cosmos.write(cand.fields, result)  # Firestore-parity store
                self._confirmed += 1
                log.info("CONFIRMED %s dev=%s corr=%.3f %s (%d/%d)", did, dev,
                         result.correlation, aud, self._confirmed, self._confirmed + self._rejected)
            else:
                self._rejected += 1
                # Rejections are high-volume (most candidates are AE false
                # positives) and already recorded in Cosmos for the dashboard ->
                # DEBUG. Confirmed detections (rare, valuable) stay at INFO.
                log.debug("rejected  %s dev=%s corr=%.3f %s %s (AE false positive)",
                          did, dev, result.correlation, result.detail, aud)
        except Exception as e:
            log.error("validation failed for %s: %s", cand.msg_id, e)
        finally:
            # Ack per-candidate the moment its verdict is durably handled (published
            # + Cosmos-written, or errored). A scale-down/kill mid-read then orphans
            # only the <= max_concurrency in-flight candidates instead of the whole
            # BATCH_COUNT read — that whole-read orphan (reclaimed after
            # reclaim_idle_ms) was the ~300 s latency-tail spike. Still at-least-once:
            # a crash before this ack redelivers just the unacked in-flight ones.
            await self._consumer.ack(cand.msg_id)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            cands = await self._consumer.read()
            if not cands:
                continue
            # Each candidate acks itself in _validate as its verdict is handled
            # (per-candidate, not one XACK for the whole read) — so a mid-read
            # scale-down/kill leaves only the in-flight candidates unacked.
            await asyncio.gather(*(self._validate(c) for c in cands), return_exceptions=True)

    async def close(self) -> None:
        if self._reg_task is not None:
            self._reg_task.cancel()
        if self._reg_redis is not None:
            try:
                await self._reg_redis.aclose()
            except Exception:  # noqa: BLE001
                pass
        await self._consumer.close()
        await self._publisher.close()
        await self._cosmos.close()


async def amain(cfg: Config) -> None:
    import signal

    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Pin chatty SDK/HTTP loggers to WARNING — per-request lines dominate Log
    # Analytics ingestion (cost) at scale; app logs keep the configured level.
    for _n in ("azure", "azure.core.pipeline.policies.http_logging_policy",
               "urllib3", "uamqp"):
        logging.getLogger(_n).setLevel(logging.WARNING)
    v = Validator(cfg)
    await v.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await v.run(stop)
    finally:
        await v.close()
