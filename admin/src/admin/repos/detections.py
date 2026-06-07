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

    async def recent(self, window_seconds: int | None = None) -> list[dict]:
        assert self._client is not None
        w = self._cfg.recent_window_seconds if window_seconds is None else window_seconds
        cutoff = int((time.time() - w) * 1000) if w and w > 0 else 0  # 0 = all time
        # newest-first, bounded
        entries = await self._client.xrevrange(
            self._cfg.detections_stream, count=self._cfg.recent_limit
        )
        out: list[dict] = []
        for _id, f in entries:
            ts = int(f.get("confirmed_ms") or f.get("captured_ms") or 0)
            if cutoff and ts and ts < cutoff:
                continue
            d = dict(f)
            d["captured_ms"] = int(f.get("captured_ms") or 0)
            d["confirmed_ms"] = int(f.get("confirmed_ms") or 0)
            d["lat"] = _f(f.get("lat"))
            d["lon"] = _f(f.get("lon"))
            d["ae_peak"] = _f(f.get("ae_peak"))
            d["ae_drone_score"] = _f(f.get("ae_drone_score"))
            # validator correlation: Kilo writes the legacy ganon_correlation field;
            # read kilo_correlation too for a clean cutover if it's renamed.
            d["validator"] = f.get("validator") or ""
            d["ganon_correlation"] = _f(f.get("kilo_correlation") or f.get("ganon_correlation"))
            out.append(d)
        return out

    async def recent_voice(self, window_seconds: int | None = None) -> list[dict]:
        # Voice removals aren't on the detections stream (they go to Cosmos +
        # voice_suppressed); nothing to surface from the local/redis source.
        return []

    async def count_recent(self, window_seconds: int | None = None) -> int:
        return len(await self.recent(window_seconds))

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

    async def recent(self, window_seconds: int | None = None) -> list[dict]:
        # Window by Cosmos write time (_ts, epoch SECONDS) — when the detection was
        # confirmed — NOT captured_ms (replayed Shaw/QST audio carries historical
        # capture timestamps that hide it) and NOT confirmed_ms (only ~60% of docs
        # carry it). _ts is always present. Drone detections only: exclude the AST
        # voice-gate audit (kind=voice / model_name=ast); the voice gate is left
        # untouched, we just keep its privacy records out of the detections view.
        # window_seconds: None -> config default; <=0 -> all time (no cutoff).
        w = self._cfg.recent_window_seconds if window_seconds is None else window_seconds
        clauses = [
            "(NOT IS_DEFINED(c.kind) OR c.kind != 'voice')",
            "(NOT IS_DEFINED(c.model_name) OR c.model_name != 'ast')",
        ]
        params = [{"name": "@limit", "value": self._cfg.recent_limit}]
        if w and w > 0:
            clauses.insert(0, "c._ts >= @cutoff")
            params.append({"name": "@cutoff", "value": int(time.time() - w)})
        query = (
            f"SELECT * FROM c WHERE {' AND '.join(clauses)} "
            "ORDER BY c._ts DESC OFFSET 0 LIMIT @limit"
        )
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            # Pipeline latency: capture -> stored (Cosmos _ts, epoch seconds).
            # For real-time sources this is processing latency (seconds); for
            # replayed Shaw/QST audio it's the replay/cursor lag (minutes-hours).
            cap, ts = item.get("captured_ms"), item.get("_ts")
            if cap and ts:
                item["latency_s"] = int(ts) - int(cap) / 1000.0
            out.append(item)
        return out

    async def recent_voice(self, window_seconds: int | None = None) -> list[dict]:
        """Voice removals recorded as kind=voice detections (the AST gate writes
        these; they never go to TAK). window_seconds: None -> default; <=0 -> all."""
        w = self._cfg.recent_window_seconds if window_seconds is None else window_seconds
        clauses = ["c.kind = 'voice'"]
        params = [{"name": "@limit", "value": self._cfg.recent_limit}]
        if w and w > 0:
            clauses.append("(c.confirmed_ms >= @cutoff OR c.captured_ms >= @cutoff)")
            params.append({"name": "@cutoff", "value": (time.time() - w) * 1000})
        query = (
            f"SELECT * FROM c WHERE {' AND '.join(clauses)} "
            "ORDER BY c.confirmed_ms DESC OFFSET 0 LIMIT @limit"
        )
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            out.append(item)
        return out

    async def count_recent(self, window_seconds: int | None = None) -> int:
        """Exact count of drone detections in the window (excl. voice). Uses _ts
        (always present) so it matches recent(). window_seconds <=0 -> all time."""
        w = self._cfg.recent_window_seconds if window_seconds is None else window_seconds
        clauses = ["(NOT IS_DEFINED(c.kind) OR c.kind != 'voice')"]
        params = []
        if w and w > 0:
            clauses.insert(0, "c._ts >= @cutoff")
            params.append({"name": "@cutoff", "value": int(time.time() - w)})
        query = f"SELECT VALUE COUNT(1) FROM c WHERE {' AND '.join(clauses)}"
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
