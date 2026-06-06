"""Detection repositories: recent confirmed detections.

  * RedisStreamDetectionRepo — reads the Redis ``detections`` stream (local/dev;
    the same stream the validator + tak_publisher use).
  * CosmosDetectionRepo — queries Cosmos (prod; the TTL'd store the validator
    mirrors to). Azure SDKs imported lazily.

Both return a list of plain dicts (newest first), each with at least
device_id, captured_ms, site, lat, lon, ae_peak, ganon_correlation.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("admin.detections")


def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


class RedisStreamDetectionRepo:
    source = "redis"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._client.ping()
        log.info("detections from redis stream %s", self._cfg.detections_stream)

    async def recent(self) -> list[dict]:
        assert self._client is not None
        cutoff = int((time.time() - self._cfg.recent_window_seconds) * 1000)
        # newest-first, bounded
        entries = await self._client.xrevrange(
            self._cfg.detections_stream, count=self._cfg.recent_limit
        )
        out: list[dict] = []
        for _id, f in entries:
            ts = int(f.get("confirmed_ms") or f.get("captured_ms") or 0)
            if ts and ts < cutoff:
                continue
            d = dict(f)
            d["captured_ms"] = int(f.get("captured_ms") or 0)
            d["confirmed_ms"] = int(f.get("confirmed_ms") or 0)
            d["lat"] = _f(f.get("lat"))
            d["lon"] = _f(f.get("lon"))
            d["ae_peak"] = _f(f.get("ae_peak"))
            d["ae_drone_score"] = _f(f.get("ae_drone_score"))
            d["ganon_correlation"] = _f(f.get("ganon_correlation"))
            out.append(d)
        return out

    async def recent_voice(self) -> list[dict]:
        # Voice removals aren't on the detections stream (they go to Cosmos +
        # voice_suppressed); nothing to surface from the local/redis source.
        return []

    async def count_recent(self) -> int:
        return len(await self.recent())

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class CosmosDetectionRepo:
    source = "cosmos"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    async def connect(self) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.cosmos_container)
        log.info("detections from cosmos %s/%s", self._cfg.cosmos_database, self._cfg.cosmos_container)

    async def recent(self) -> list[dict]:
        cutoff = (time.time() - self._cfg.recent_window_seconds) * 1000
        # Window by confirmed_ms (when detected), not captured_ms (when the audio
        # was recorded) — Shaw/QST audio lags minutes-to-hours, so captured_ms
        # under-counts the last hour. Drone detections only (exclude kind=voice).
        query = (
            "SELECT * FROM c WHERE c.confirmed_ms >= @cutoff "
            "AND (NOT IS_DEFINED(c.kind) OR c.kind != 'voice') "
            "ORDER BY c.confirmed_ms DESC OFFSET 0 LIMIT @limit"
        )
        params = [
            {"name": "@cutoff", "value": cutoff},
            {"name": "@limit", "value": self._cfg.recent_limit},
        ]
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            out.append(item)
        return out

    async def recent_voice(self) -> list[dict]:
        """Voice removals recorded as kind=voice detections (the AST gate writes
        these; they never go to TAK)."""
        cutoff = (time.time() - self._cfg.recent_window_seconds) * 1000
        query = (
            "SELECT * FROM c WHERE c.kind = 'voice' "
            "AND (c.confirmed_ms >= @cutoff OR c.captured_ms >= @cutoff) "
            "ORDER BY c.confirmed_ms DESC OFFSET 0 LIMIT @limit"
        )
        params = [
            {"name": "@cutoff", "value": cutoff},
            {"name": "@limit", "value": self._cfg.recent_limit},
        ]
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            out.append(item)
        return out

    async def count_recent(self) -> int:
        """Exact count of drone detections confirmed in the window (excl. voice)."""
        cutoff = (time.time() - self._cfg.recent_window_seconds) * 1000
        query = (
            "SELECT VALUE COUNT(1) FROM c WHERE c.confirmed_ms >= @cutoff "
            "AND (NOT IS_DEFINED(c.kind) OR c.kind != 'voice')"
        )
        params = [{"name": "@cutoff", "value": cutoff}]
        async for n in self._container.query_items(query=query, parameters=params):
            return int(n)
        return 0

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None


def build_detection_repo(cfg):
    if cfg.detections_source == "cosmos":
        return CosmosDetectionRepo(cfg)
    return RedisStreamDetectionRepo(cfg)
