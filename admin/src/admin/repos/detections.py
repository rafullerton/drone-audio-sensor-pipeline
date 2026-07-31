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

from ..site import normalize_site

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

    async def recent(self, window_seconds: int | None = None, limit: int | None = None,
                     orgs: list[str] | None = None) -> list[dict]:
        assert self._client is not None
        w = self._cfg.recent_window_seconds if window_seconds is None else window_seconds
        cutoff = int((time.time() - w) * 1000) if w and w > 0 else 0  # 0 = all time
        # newest-first, bounded
        entries = await self._client.xrevrange(
            self._cfg.detections_stream, count=int(limit or self._cfg.recent_limit)
        )
        orgset = set(orgs) if orgs else None
        out: list[dict] = []
        for _id, f in entries:
            ts = int(f.get("confirmed_ms") or f.get("captured_ms") or 0)
            if cutoff and ts and ts < cutoff:
                continue
            if orgset is not None and (f.get("org") or "") not in orgset:
                continue
            d = dict(f)
            d["captured_ms"] = int(f.get("captured_ms") or 0)
            d["confirmed_ms"] = int(f.get("confirmed_ms") or 0)
            d["lat"] = _f(f.get("lat"))
            d["lon"] = _f(f.get("lon"))
            d["ae_peak"] = _f(f.get("ae_peak"))
            d["ae_drone_score"] = _f(f.get("ae_drone_score"))
            # validator-agnostic correlation: prefer the new validator_correlation,
            # fall back to kilo_correlation / the legacy ganon_correlation. Kept under
            # the internal key `ganon_correlation` so the template need not change.
            d["validator"] = f.get("validator") or ""
            d["ganon_correlation"] = _f(f.get("validator_correlation") or f.get("kilo_correlation") or f.get("ganon_correlation"))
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

    # Device-vs-server clock skew this large or more is treated as a bad/absent
    # capture stamp (blank latency) rather than real-time; within it, a negative
    # latency is phone clock skew on a live detection and shows as ~0s.
    _SKEW_TOL_S = 300.0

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

    async def recent(self, window_seconds: int | None = None, limit: int | None = None,
                     orgs: list[str] | None = None) -> list[dict]:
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
        params = [{"name": "@limit", "value": int(limit or self._cfg.recent_limit)}]
        if w and w > 0:
            clauses.insert(0, "c._ts >= @cutoff")
            params.append({"name": "@cutoff", "value": int(time.time() - w)})
        if orgs:  # server-side org scope (§14): the LIMIT then applies to the
            names = [f"@org{i}" for i in range(len(orgs))]  # caller's org, not the
            clauses.append(f"c.org IN ({', '.join(names)})")  # whole fleet — org is
            params.extend({"name": n, "value": o} for n, o in zip(names, orgs))  # stamped at write
        query = (
            f"SELECT * FROM c WHERE {' AND '.join(clauses)} "
            "ORDER BY c._ts DESC OFFSET 0 LIMIT @limit"
        )
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            # Two latencies to "detection made" (confirmed_ms; fall back to the
            # Cosmos store time _ts for older docs without confirmed_ms):
            #   sensor-detect = captured_ms (DEVICE clock) -> detect. End-to-end
            #     real-world latency; for replayed Shaw/QST audio it's the replay
            #     lag (captured_ms is the historical recording time). Device clocks
            #     run a few seconds ahead, so live phones compute a small NEGATIVE
            #     value — clamp skew within tolerance to 0 (else "—").
            #   data-detect = received_ms (SERVER clock, stamped at ingest) ->
            #     detect. Skew-free in-cloud processing time (voice gate queue + AE
            #     + candidate queue + validator). Absent for pre-received_ms docs.
            ts = item.get("_ts")
            detect_ms = item.get("confirmed_ms") or (int(ts) * 1000 if ts else None)
            cap, rcv = item.get("captured_ms"), item.get("received_ms")
            if cap and detect_ms:
                sd = (int(detect_ms) - int(cap)) / 1000.0
                if sd < 0:
                    sd = 0.0 if sd > -self._SKEW_TOL_S else None
                if sd is not None:
                    item["sensor_detect_s"] = sd
            if rcv and detect_ms:
                item["data_detect_s"] = max(0.0, (int(detect_ms) - int(rcv)) / 1000.0)
            item["site"] = normalize_site(item.get("site"), item.get("device_id"), item.get("origin"))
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
