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

import datetime
import logging
import time

log = logging.getLogger("admin.catalog")

# Tier ordered by how available it is. An hour that mixes tiers is reported as
# its COLDEST window: if any part of the hour needs rehydration, the hour is not
# fully online, and the grid must not imply otherwise.
_TIER_RANK = {"Hot": 0, "Cool": 1, "Cold": 2, "Archive": 3}


def split_hour(hour: str) -> tuple[str, int] | None:
    """``"YYYY/MM/DD/HH"`` or ``"YYYY/MM/DD/HH-MMSS"`` -> ``("YYYY-MM-DD", HH)``.

    The archiver's window stem gained a ``-MMSS`` suffix when the OWA ring moved
    to 15-minute buckets (2026-08-07), so ``hour``/``hour_key`` stopped being a
    fixed-width hour key. Anything that treats them as one silently drops every
    sub-hour window — bucket through here instead. Windows are aligned to
    :00/:15/:30/:45 and never straddle an hour, so the stem's HH is the bucket.
    """
    parts = (hour or "").split("/")
    if len(parts) != 4:
        return None
    y, m, d, stem = parts
    if not stem[:2].isdigit():        # "-15" would int() to a negative hour
        return None
    hh = int(stem[:2])
    if not 0 <= hh <= 23:
        return None
    return f"{y}-{m}-{d}", hh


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
        ``{tier: {device_id: {hours, windows, bytes, first, last, site}}}``.
        Per-device ``site`` is kept raw so the caller can normalize + RBAC-filter.

        ``hours`` is real audio duration (``duration_s``), NOT a row count — one
        row stopped meaning one hour when 15-minute windows landed, and counting
        rows over-reports every OWA device 4x.
        """
        if self._container is None:
            return {}
        tiers: dict[str, dict] = {}
        query = ("SELECT c.device_id, c.site, c.hour, c.size_bytes, c.duration_s, "
                 "c.written_at_ms, c.tier FROM c")
        async for d in self._container.query_items(query=query):
            tier = d.get("tier") or self.derive_tier(int(d.get("written_at_ms") or 0))
            dev = d.get("device_id") or "?"
            hour = (d.get("hour") or "").replace("/", "-") + "Z"
            devs = tiers.setdefault(tier, {})
            dv = devs.setdefault(dev, {"hours": 0.0, "windows": 0, "bytes": 0,
                                       "first": hour, "last": hour,
                                       "site": d.get("site")})
            dv["hours"] += float(d.get("duration_s") or 0) / 3600.0
            dv["windows"] += 1
            dv["bytes"] += int(d.get("size_bytes") or 0)
            if hour:
                dv["first"] = min(dv["first"] or hour, hour)
                dv["last"] = max(dv["last"] or hour, hour)
        return tiers

    async def sensors(self) -> list[dict]:
        """``[{device_id, site}]`` for the Availability selector. DISTINCT is
        evaluated server-side so this stays cheap next to a full coverage scan."""
        if self._container is None:
            return []
        out: list[dict] = []
        query = "SELECT DISTINCT c.device_id, c.site FROM c"
        async for d in self._container.query_items(query=query):
            if d.get("device_id"):
                out.append({"device_id": d["device_id"], "site": d.get("site") or ""})
        out.sort(key=lambda x: x["device_id"])
        return out

    async def hourly_coverage(self, device_id: str, *, days: int = 30,
                              end: str = "") -> dict:
        """Per-hour archive coverage for ONE sensor over a UTC date window —
        the data behind the hourly grid.

        Returns ``{cells: {"YYYY-MM-DD": {hour: {sec, tier}}}, dates, covered_pct,
        total_sec, span_sec, latest_ms, site, first, last}``. Single-partition
        (partition key is ``device_id``), so this is a point read regardless of
        how large the catalog grows.
        """
        empty = {"cells": {}, "dates": [], "covered_pct": 0.0, "total_sec": 0,
                 "span_sec": 0, "latest_ms": 0, "site": "", "first": "", "last": ""}
        if self._container is None or not device_id:
            return empty
        try:
            end_d = (datetime.date.fromisoformat(end) if end
                     else datetime.datetime.now(datetime.timezone.utc).date())
        except ValueError:
            end_d = datetime.datetime.now(datetime.timezone.utc).date()
        days = max(1, min(int(days or 30), 365))
        start_d = end_d - datetime.timedelta(days=days - 1)
        lo = int(datetime.datetime.combine(
            start_d, datetime.time.min, datetime.timezone.utc).timestamp() * 1000)
        hi = int(datetime.datetime.combine(
            end_d, datetime.time.max, datetime.timezone.utc).timestamp() * 1000)

        cells: dict[str, dict[int, dict]] = {}
        total_sec = 0
        latest_ms = 0
        site = ""
        first = last = ""
        query = ("SELECT c.hour, c.duration_s, c.tier, c.written_at_ms, c.site, "
                 "c.last_captured_ms FROM c WHERE c.device_id=@d "
                 "AND c.last_captured_ms >= @lo AND c.last_captured_ms <= @hi")
        params = [{"name": "@d", "value": device_id},
                  {"name": "@lo", "value": lo}, {"name": "@hi", "value": hi}]
        async for d in self._container.query_items(
                query=query, parameters=params, partition_key=device_id):
            bucket = split_hour(d.get("hour") or "")
            if not bucket:
                continue
            date, hh = bucket
            sec = int(float(d.get("duration_s") or 0))
            tier = d.get("tier") or self.derive_tier(int(d.get("written_at_ms") or 0))
            cell = cells.setdefault(date, {}).setdefault(hh, {"sec": 0, "tier": tier})
            cell["sec"] += sec
            if _TIER_RANK.get(tier, 9) > _TIER_RANK.get(cell["tier"], 9):
                cell["tier"] = tier            # coldest window wins
            total_sec += sec
            latest_ms = max(latest_ms, int(d.get("last_captured_ms") or 0))
            site = site or (d.get("site") or "")
            stamp = (d.get("hour") or "").replace("/", "-")
            if stamp:
                first = min(first or stamp, stamp)
                last = max(last or stamp, stamp)

        # An hour never holds more than 3600s of audio; clamp so a re-flush that
        # double-counts can't render >100%.
        for hours in cells.values():
            for cell in hours.values():
                cell["sec"] = min(cell["sec"], 3600)
        dates = [(end_d - datetime.timedelta(days=i)).isoformat() for i in range(days)]
        span_sec = days * 86400
        return {"cells": cells, "dates": dates, "total_sec": total_sec,
                "span_sec": span_sec,
                "covered_pct": round(100.0 * total_sec / span_sec, 1) if span_sec else 0.0,
                "latest_ms": latest_ms, "site": site, "first": first, "last": last,
                "start": start_d.isoformat(), "end": end_d.isoformat()}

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
