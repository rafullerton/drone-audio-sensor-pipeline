"""Detection repository for browse / map / facets / timeseries.

Same two-backend shape as the admin dashboard:
  * RedisStreamDetectionRepo — reads the Redis ``detections`` stream (local/dev).
  * CosmosDetectionRepo — queries the Cosmos detections container (prod).

Returns plain dicts (newest first) with at least device_id, captured_ms, site,
lat, lon, model_name, ae_peak, ganon_correlation, confirmed.

NOTE (history tension): the Cosmos detections container carries a ~1 h TTL
(Firestore parity for the admin's recent view), so browse/map here only sees the
last hour. A real history view needs a longer-retention detections container or
a bumped TTL — decided at the data layer, not here.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("review.detections")


def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _normalize(f: dict) -> dict:
    d = dict(f)
    d["captured_ms"] = int(f.get("captured_ms") or 0)
    d["confirmed_ms"] = int(f.get("confirmed_ms") or 0)
    d["lat"] = _f(f.get("lat"))
    d["lon"] = _f(f.get("lon"))
    d["ae_peak"] = _f(f.get("ae_peak"))
    d["ae_drone_score"] = _f(f.get("ae_drone_score"))
    # The validator (now Kilo Lani) writes its score into the legacy
    # ganon_correlation field; read kilo_correlation too for a clean cutover.
    d["validator"] = f.get("validator") or ""
    d["ganon_correlation"] = _f(f.get("kilo_correlation") or f.get("ganon_correlation"))
    return d


class RedisStreamDetectionRepo:
    source = "redis"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._client.ping()
        log.info("detections from redis stream %s", self._cfg.detections_stream)

    async def recent(self, window_seconds=None, start_ms=None, end_ms=None) -> list[dict]:
        assert self._client is not None
        if start_ms is not None and end_ms is not None:
            lo, hi = int(start_ms), int(end_ms)
        else:
            w = window_seconds or self._cfg.recent_window_seconds
            lo, hi = int((time.time() - w) * 1000), None
        entries = await self._client.xrevrange(
            self._cfg.detections_stream, count=self._cfg.recent_limit
        )
        out: list[dict] = []
        for _id, f in entries:
            ts = int(f.get("confirmed_ms") or f.get("captured_ms") or 0)
            if ts and ts < lo:
                continue
            if hi is not None and ts and ts > hi:
                continue
            out.append(_normalize(f))
        return out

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

    async def recent(self, window_seconds=None, start_ms=None, end_ms=None) -> list[dict]:
        # Filter/order by Cosmos write time (_ts, epoch SECONDS) — i.e. when the
        # detection was confirmed — NOT captured_ms. Replayed audio (Shaw) carries
        # historical capture timestamps, so a captured_ms window hides freshly
        # confirmed detections. The doc has no confirmed_ms; _ts is the real-time
        # signal. Exclude the AST voice-gate audit (model_name="ast"/kind="voice").
        voice = ('AND (NOT IS_DEFINED(c.model_name) OR c.model_name != "ast") '
                 'AND (NOT IS_DEFINED(c.kind) OR c.kind != "voice") ')
        if start_ms is not None and end_ms is not None:
            where = "c._ts >= @lo AND c._ts <= @hi "
            params = [{"name": "@lo", "value": int(start_ms / 1000)},
                      {"name": "@hi", "value": int(end_ms / 1000)}]
        else:
            w = window_seconds or self._cfg.recent_window_seconds
            where = "c._ts >= @cutoff "
            params = [{"name": "@cutoff", "value": int(time.time() - w)}]
        params.append({"name": "@limit", "value": self._cfg.recent_limit})
        query = f"SELECT * FROM c WHERE {where}{voice}ORDER BY c._ts DESC OFFSET 0 LIMIT @limit"
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            out.append(_normalize(item))
        return out

    async def total(self) -> int:
        """Total docs in the container (no window) — confirms the validator is
        actually writing detections to Cosmos."""
        async for n in self._container.query_items(query="SELECT VALUE COUNT(1) FROM c"):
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


# ---- derived views (computed in-process over recent(); cheap for the scaffold) ----

def facets(dets: list[dict]) -> dict:
    """Faceted filter values + counts (site / model / confirmed)."""
    def tally(key: str, getter) -> dict:
        out: dict = {}
        for d in dets:
            out[getter(d)] = out.get(getter(d), 0) + 1
        return out

    return {
        "site": tally("site", lambda d: d.get("site") or "—"),
        "model_name": tally("model_name", lambda d: d.get("model_name") or "—"),
        "confirmed": tally("confirmed", lambda d: str(d.get("confirmed", ""))),
        "total": len(dets),
    }


def geo_points(dets: list[dict]) -> list[dict]:
    """Map-ready points: only detections that carry coordinates."""
    return [
        {
            "device_id": d.get("device_id"),
            "site": d.get("site"),
            "lat": d["lat"],
            "lon": d["lon"],
            "captured_ms": d["captured_ms"],
            "ae_peak": d.get("ae_peak"),
            "ganon_correlation": d.get("ganon_correlation"),
        }
        for d in dets
        if d.get("lat") is not None and d.get("lon") is not None
    ]


def timeseries(dets: list[dict], bucket_seconds: int = 60) -> list[dict]:
    """Detection counts bucketed by captured_ms (oldest→newest)."""
    if not dets:
        return []
    bucket_ms = bucket_seconds * 1000
    buckets: dict[int, int] = {}
    for d in dets:
        ts = d.get("captured_ms") or 0
        if not ts:
            continue
        b = (ts // bucket_ms) * bucket_ms
        buckets[b] = buckets.get(b, 0) + 1
    return [{"bucket_ms": k, "count": buckets[k]} for k in sorted(buckets)]
