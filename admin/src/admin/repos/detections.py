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


def _i(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# OWA / Thrifty detections are single-pass: published straight to the Redis
# `detections` stream, bypassing the validator, so they NEVER reach Cosmos. The
# Cosmos repo supplements its results with these recent stream entries so
# OCONUS/OWA detections still appear on the Detections page + map. Marker below.
_OWA_VALIDATOR = "thrifty-direct"


def _detect_ms(item: dict) -> int:
    """Best 'detection made' epoch-ms for sorting across Cosmos (_ts, seconds) and
    Redis-stream (confirmed/captured_ms) sources."""
    return _i(item.get("confirmed_ms")) or ((_i(item.get("_ts")) or 0) * 1000) \
        or _i(item.get("captured_ms")) or 0


def _map_owa(f: dict) -> dict:
    """Map a Redis `detections`-stream OWA entry to the same dict shape the
    Detections page renders for Cosmos docs (id, site, coords, latencies)."""
    detect = _i(f.get("confirmed_ms")) or _i(f.get("captured_ms"))
    cap, rcv = _i(f.get("captured_ms")), _i(f.get("received_ms"))
    d = {
        "id": f.get("detection_id") or "",
        "detection_id": f.get("detection_id") or "",
        "device_id": f.get("device_id") or "",
        "captured_ms": cap, "confirmed_ms": _i(f.get("confirmed_ms")), "received_ms": rcv,
        "lat": _f(f.get("lat")), "lon": _f(f.get("lon")),
        "model_name": f.get("model_name") or "", "model_version": f.get("model_version") or "",
        "ae_peak": _f(f.get("ae_peak")),
        "validator": f.get("validator") or "",
        "ganon_correlation": _f(f.get("validator_correlation") or f.get("kilo_correlation")
                                or f.get("ganon_correlation")),
        "origin": f.get("origin") or "",
    }
    if cap and detect:
        sd = (detect - cap) / 1000.0
        d["sensor_detect_s"] = sd if sd >= 0 else (0.0 if sd > -300 else None)
    if rcv and detect:
        d["data_detect_s"] = max(0.0, (detect - rcv) / 1000.0)
    d["site"] = normalize_site(f.get("site"), f.get("device_id"), f.get("origin"))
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
        self._owa = None   # Redis client for the OWA (thrifty-direct) supplement

    async def connect(self) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.cosmos_container)
        log.info("detections from cosmos %s/%s", self._cfg.cosmos_database, self._cfg.cosmos_container)
        # OWA/Thrifty detections bypass the validator (single-pass to the Redis
        # `detections` stream) → never in Cosmos. Supplement from Redis best-effort.
        try:
            self._owa = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
            await self._owa.ping()
            log.info("OWA supplement enabled (redis stream %s)", self._cfg.detections_stream)
        except Exception as e:  # noqa: BLE001 — supplement is best-effort
            log.warning("OWA supplement disabled (redis unavailable): %s", e)
            self._owa = None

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
        return await self._merge_owa(out, w)

    async def _merge_owa(self, out: list[dict], window_seconds) -> list[dict]:
        """Supplement Cosmos results with recent OWA/Thrifty detections from the
        Redis `detections` stream (they bypass the validator → never in Cosmos).
        Bounded by the stream's retention; deduped by id; re-sorted newest-first.
        Best-effort — any failure just returns the Cosmos-only list."""
        r = self._owa
        if r is None:
            return out
        try:
            entries = await r.xrevrange(self._cfg.detections_stream, count=self._cfg.recent_limit)
        except Exception as e:  # noqa: BLE001
            log.warning("OWA stream read failed: %s", e)
            return out
        cutoff_ms = int((time.time() - window_seconds) * 1000) if window_seconds and window_seconds > 0 else 0
        seen = {(i.get("id") or i.get("detection_id")) for i in out}
        for _id, f in entries:
            if f.get("validator") != _OWA_VALIDATOR:
                continue  # OWA single-pass only; quad/Phantom already come from Cosmos
            did = f.get("detection_id") or ""
            if did and did in seen:
                continue
            t = _i(f.get("confirmed_ms")) or _i(f.get("captured_ms")) or 0
            if cutoff_ms and t and t < cutoff_ms:
                continue
            out.append(_map_owa(f))
            if did:
                seen.add(did)
        out.sort(key=_detect_ms, reverse=True)
        return out[: self._cfg.recent_limit]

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
        if self._owa is not None:
            await self._owa.aclose()
        self._client = self._container = self._credential = self._owa = None


def build_detection_repo(cfg):
    if cfg.detections_source == "cosmos":
        return CosmosDetectionRepo(cfg)
    return RedisStreamDetectionRepo(cfg)
