"""Audio-coverage availability from the Cosmos ``audio_catalog`` — fast, no blob
walk. Ported from the review service so the Availability view lives behind the
admin's auth + site-RBAC.

The archiver upserts one small doc per hourly FLAC (partition ``/device_id``,
with ``written_at_ms`` + a stored ``tier``). Current tier is the stored field
(backfill set it; tier_sync keeps it current); we age-derive only as a fallback
when it's absent. Zero blob I/O, no Archive rehydration. Uses the admin's shared
managed identity (DefaultAzureCredential + the account-scoped Cosmos Data
Contributor role, same as the detections repo). Degrades to empty if the
container is missing/unreachable.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.catalog")


class CatalogRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return bool(self._cfg.cosmos_endpoint)

    async def connect(self) -> None:
        if not self.configured:
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.replay_catalog_container)
        log.info("audio catalog: %s/%s", self._cfg.cosmos_database, self._cfg.replay_catalog_container)

    def derive_tier(self, written_at_ms: int) -> str:
        if not written_at_ms:
            return "Hot"
        age_days = (time.time() * 1000 - written_at_ms) / 86_400_000
        if age_days < self._cfg.cool_after_days:
            return "Hot"
        if age_days < self._cfg.archive_after_days:
            return "Cool"
        return "Archive"

    async def coverage(self) -> dict:
        """Coverage grouped by tier, then device:
        ``{tier: {device_id: {hours, bytes, first, last, site}}}``. Per-device
        ``site`` is kept raw so the caller can normalize + RBAC-filter."""
        if self._container is None:
            return {}
        tiers: dict[str, dict] = {}
        query = ("SELECT c.device_id, c.site, c.hour, c.size_bytes, "
                 "c.written_at_ms, c.tier FROM c")
        async for d in self._container.query_items(query=query):
            tier = d.get("tier") or self.derive_tier(int(d.get("written_at_ms") or 0))
            dev = d.get("device_id") or "?"
            hour = (d.get("hour") or "").replace("/", "-") + "Z"
            devs = tiers.setdefault(tier, {})
            dv = devs.setdefault(dev, {"hours": 0, "bytes": 0, "first": hour,
                                       "last": hour, "site": d.get("site")})
            dv["hours"] += 1
            dv["bytes"] += int(d.get("size_bytes") or 0)
            if hour:
                dv["first"] = min(dv["first"] or hour, hour)
                dv["last"] = max(dv["last"] or hour, hour)
        return tiers

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._credential = self._container = None


async def live_coverage(cfg) -> dict:
    """The 'Live' availability stage: audio buffered in Redis right now —
    memory-only, MAXLEN-bounded, not yet archived to Blob. Scans the tail of the
    live stream (most-recent ``live_scan`` bursts) PLUS the edge-detection
    segments ring (Stillhouse event audio, which bypasses the cascade and would
    otherwise be invisible here until the hourly archive), groups by device.
    Returns ``{devices: {dev: {hours, bytes, first, last, site}}}`` shaped like
    the catalog tiers — here ``hours`` is the buffered-burst count. Binary read
    (``decode_responses=False``) because burst entries carry raw FLAC bytes.
    """
    import datetime
    import redis.asyncio as aioredis

    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    try:
        await client.ping()
        devices: dict[str, dict] = {}
        # Scan EVERY live burst ring, not just the quad stream: the OWA/OCONUS ring
        # and the hold ring split off from audio_bursts, so scanning only
        # cfg.live_stream drops every overseas/no-position device from Live.
        streams = [cfg.live_stream]
        for extra in (getattr(cfg, "live_owa_stream", ""),
                      getattr(cfg, "live_hold_stream", ""),
                      getattr(cfg, "live_segments_stream", "")):
            extra = (extra or "").strip()
            if extra and extra not in streams:
                streams.append(extra)
        for stream in streams:
            try:
                entries = await client.xrevrange(stream, count=cfg.live_scan)
            except Exception:  # segments ring may not exist yet — bursts still shown
                continue
            for _id, f in entries:
                audio = f.get(b"audio")
                if not audio:
                    continue
                dev = (f.get(b"device_id") or b"").decode("utf-8", "ignore") or "?"
                cap = int(f.get(b"captured_ms", b"0") or 0)
                site = (f.get(b"site") or b"").decode("utf-8", "ignore")
                dv = devices.setdefault(dev, {"hours": 0, "bytes": 0, "site": site,
                                              "_first": cap, "_last": cap})
                dv["hours"] += 1
                dv["bytes"] += len(audio)
                if cap:
                    dv["_first"] = min(dv["_first"] or cap, cap)
                    dv["_last"] = max(dv["_last"], cap)

        def _iso(ms):
            return (datetime.datetime.utcfromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%SZ")
                    if ms else "—")

        for dv in devices.values():
            dv["first"] = _iso(dv.pop("_first"))
            dv["last"] = _iso(dv.pop("_last"))
        return {"devices": devices}
    finally:
        await client.aclose()
