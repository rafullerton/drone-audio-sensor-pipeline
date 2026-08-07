"""Detections→Cosmos mirror for validator-less producers.

The quad cascade's validator mirrors every confirmed detection to Cosmos —
that's what the admin pages read (ADMIN_DETECTIONS_SOURCE=cosmos). The OWA
pipeline's DirectDetectionPublisher (validator=thrifty-direct) publishes
straight to the `detections` stream with NO validator stage, so its records
reached TAK and the tracker but never Cosmos: invisible on the Detections
page, no map pulses, no history.

This task consumes the stream under its own consumer group (created at id=0,
so the first run RETROACTIVELY mirrors everything still in the ring) and
upserts thrifty-direct records into the same container with the validator's
doc shape. Upserts are idempotent by detection id; validator-written and
sim-mirrored records are skipped (already in Cosmos).

Hosted in the admin because it already holds Cosmos write credentials (the
track-sim mirror proved the role) and runs a single always-on replica.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

from .site import normalize_site, org_for

log = logging.getLogger("admin.mirror")

# Activation gate: OFF by default. Joe is holding activation until Thrifty's
# false-positive rate is tuned down (2026-07-15) — the backfill would flood the
# Detections page with the noisy HM-station records. Enable with
# MIRROR_ENABLED=1 on the admin app when ready.
ENABLED = os.environ.get("MIRROR_ENABLED", "0").strip().lower() in ("1", "true", "yes")
STREAM = os.environ.get("MIRROR_DETECTIONS_STREAM", "detections")
GROUP = os.environ.get("MIRROR_GROUP", "cosmos-mirror")
# Validators whose records exist ONLY on the stream. The validator service
# mirrors its own (ganon/specter/kilo...); the track sim mirrors test_sim.
# The OWA direct-publish detector is transitioning from **Thrifty**
# (validator=thrifty-direct) to **Navi** (validator=navi-direct, superseded it
# 2026-08-07). We mirror BOTH during the changeover so neither OWA detector goes
# dark on the Detections page; drop "thrifty-direct" once Thrifty is fully
# decommissioned.
MIRROR_VALIDATORS = {"thrifty-direct", "navi-direct"}
TTL_S = int(os.environ.get("MIRROR_TTL_S", str(30 * 24 * 3600)))   # 30 d, like validator


def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _i(v):
    try:
        return int(float(v)) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


class DetectionMirror:
    """Background task: XREADGROUP detections -> Cosmos upsert. Best-effort —
    a mirror failure logs and retries via the pending list, never crashes the
    admin. Redis client and Cosmos container are injected post-connect."""

    def __init__(self) -> None:
        self._redis_url = ""    # own connection — see _run
        self._r = None          # placeholder until _run connects
        self._cosmos = None     # Cosmos detections ContainerProxy (write)
        self._task: asyncio.Task | None = None
        self._consumer = os.environ.get("HOSTNAME", "admin-mirror")
        self.mirrored = 0

    def start(self) -> None:
        if not ENABLED:
            log.info("detections→Cosmos mirror present but DISABLED "
                     "(set MIRROR_ENABLED=1 to activate)")
            return
        if not self._redis_url or self._cosmos is None:
            log.warning("detection mirror NOT started (redis=%s cosmos=%s)",
                        bool(self._redis_url), bool(self._cosmos))
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._r is not None:
            try:
                await self._r.aclose()
            except Exception:  # noqa: BLE001
                pass
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _run(self) -> None:
        # Dedicated connection: the shared sensors client's socket_timeout is
        # shorter than our 5 s blocking XREADGROUP, so idle blocks tripped
        # timeout warnings every loop. Same lesson as the tracker service:
        # socket_timeout must exceed the block interval.
        import redis.asyncio as aioredis
        self._r = aioredis.from_url(self._redis_url, decode_responses=True,
                                    socket_timeout=15, socket_connect_timeout=10,
                                    health_check_interval=30)
        try:
            # id="0": the group's first creation replays the WHOLE ring —
            # that's the retroactive backfill of every stranded OWA detection.
            await self._r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
            log.info("mirror group %r created at stream head=0 (backfill pass)", GROUP)
        except Exception:  # noqa: BLE001 — group exists
            pass
        log.info("detections→Cosmos mirror up (validators=%s)", MIRROR_VALIDATORS)
        while True:
            try:
                resp = await self._r.xreadgroup(GROUP, self._consumer,
                                                {STREAM: ">"}, count=100, block=5000)
                if not resp:
                    continue
                acks = []
                for _stream, entries in resp:
                    for eid, f in entries:
                        try:
                            if await self._mirror_one(f):
                                self.mirrored += 1
                            acks.append(eid)
                        except Exception as e:  # noqa: BLE001 — leave in PEL, retry later
                            log.warning("mirror failed for %s: %s", eid, e)
                if acks:
                    await self._r.xack(STREAM, GROUP, *acks)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("mirror loop error: %s — retrying in 5s", e)
                await asyncio.sleep(5)

    async def _mirror_one(self, f: dict) -> bool:
        if (f.get("validator") or "") not in MIRROR_VALIDATORS:
            return False
        det_id = f.get("detection_id") or ""
        if not det_id:
            return False
        doc = {
            "id": det_id,
            "device_id": f.get("device_id") or "?",   # partition key
            "seq": f.get("seq") or "",
            "origin": f.get("origin") or "gov",
            "captured_ms": _f(f.get("captured_ms")),
            "received_ms": _f(f.get("received_ms")),
            "confirmed_ms": _i(f.get("confirmed_ms")) or int(time.time() * 1000),
            "site": f.get("site") or "",
            "lat": _f(f.get("lat")),
            "lon": _f(f.get("lon")),
            "model_name": f.get("model_name") or "",
            "model_version": f.get("model_version") or "",
            "ae_drone_score": _f(f.get("ae_drone_score")),
            "ae_peak": _f(f.get("ae_peak")),
            "ae_seconds_over": _f(f.get("ae_seconds_over")),
            "validator": f.get("validator"),
            "ganon_correlation": _f(f.get("ganon_correlation")),
            "ganon_detail": f.get("ganon_detail") or "",
            "confirmed": True,
            "ttl": TTL_S,
        }
        # Server-authoritative site + org, same fields the validator (Phantom) and
        # ingest (Cask) upsert paths stamp — so OWA/thrifty-direct detections are
        # org-queryable server-side (WHERE c.org = @org) too. Uses the admin's own
        # canonical normalize_site/org_for (site.py), which is the parity reference
        # the pipeline copies are checked against. Derived from device_id/site.
        site_norm = normalize_site(doc["site"], doc["device_id"], doc["origin"])
        doc["site_norm"] = site_norm
        doc["org"] = org_for(site_norm)
        await self._cosmos.upsert_item(doc)
        return True
