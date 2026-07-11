"""Live tracker service (P2).

A worker in the house pattern (like detector/validator): consumes the confirmed
`detections` Redis stream under its OWN consumer group (read-only w.r.t. the
pipeline — acks immediately, never blocks other consumers), keeps a sliding
window of recent detections, re-runs the fusion engine when new data arrives,
and publishes the confirmed tracks as a GeoJSON FeatureCollection to a Redis
key (`tracks:live`) for the admin map to poll.

Stateless beyond the in-memory window: on restart it re-reads nothing and simply
rebuilds from new detections (tracks:live carries a TTL so a dead service's
tracks age out of the map rather than freezing on it).

Env:
  REDIS_URL                    rediss://... (required)
  DETECTIONS_STREAM            default "detections"
  TRACKER_GROUP                default "tracker"
  TRACKS_KEY                   default "tracks:live"
  TRACKER_WINDOW_S             fusion window, default 900 (15 min)
  TRACKER_TRACK_TTL_S          tracks:live key TTL, default 120
  TRACKER_REFUSE_INTERVAL_S    min seconds between re-fusions, default 5
  + the TrackerConfig knobs (TRACKER_SPEED_*, TRACKER_MIN_*, ...)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections import deque

from .config import TrackerConfig
from .fuse import fuse

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("tracker.service")

REDIS_URL = os.environ.get("REDIS_URL", "")
STREAM = os.environ.get("DETECTIONS_STREAM", "detections")
GROUP = os.environ.get("TRACKER_GROUP", "tracker")
CONSUMER = os.environ.get("HOSTNAME", "tracker-0")
TRACKS_KEY = os.environ.get("TRACKS_KEY", "tracks:live")
WINDOW_S = float(os.environ.get("TRACKER_WINDOW_S", "900"))
TRACK_TTL_S = int(os.environ.get("TRACKER_TRACK_TTL_S", "120"))
REFUSE_INTERVAL_S = float(os.environ.get("TRACKER_REFUSE_INTERVAL_S", "5"))
# Confirmed tracks are also mirrored to a history hash so a track that ages out
# of the live window (or a completed test run) stays reviewable. Keyed by
# track_id; pruned past HISTORY_TTL. tracks:live stays the ephemeral map key.
HISTORY_KEY = os.environ.get("TRACKS_HISTORY_KEY", "tracks:history")
HISTORY_INDEX_KEY = HISTORY_KEY + ":index"
HISTORY_TTL_S = int(os.environ.get("TRACKER_HISTORY_TTL_S", str(48 * 3600)))
# Admin "clear tracks": the dashboard stamps a ms timestamp here; a value newer
# than our last-seen one means drop the in-memory fusion window (the admin has
# already deleted tracks:live/history). Lets operators reset between test runs
# without restarting the app.
RESET_KEY = os.environ.get("TRACKS_RESET_KEY", "tracks:reset")
# Sensor field (positions + ring + liveness) for negative-evidence checks on
# 2-sensor chains: refreshed from the receiver-maintained heartbeat hash.
SENSORS_HASH = os.environ.get("SENSORS_HASH", "sensors:audio")
FIELD_REFRESH_S = float(os.environ.get("TRACKER_FIELD_REFRESH_S", "60"))


def _dec(v) -> str:
    return v.decode(errors="replace") if isinstance(v, (bytes, bytearray)) else str(v)


def _num(s):
    try:
        f = float(s)
        return f
    except (TypeError, ValueError):
        return None


def to_record(fields: dict) -> dict | None:
    """Stream entry -> the engine's detection-record shape. None if unusable."""
    f = {_dec(k): _dec(v) for k, v in fields.items()}
    lat, lon = _num(f.get("lat")), _num(f.get("lon"))
    if lat is None or lon is None:
        return None
    validator = f.get("validator") or f.get("model_name") or ""
    v_low = validator.lower()
    ring = f.get("ring") or ("owa" if ("thrifty" in v_low or "owa" in v_low) else "quad")
    rec = {
        "id": f.get("detection_id") or "",
        "device_id": f.get("device_id") or "?",
        "site": f.get("site") or "",
        "lat": lat, "lon": lon,
        "ae_peak": _num(f.get("ae_peak")) or 0.0,
        "validator": validator,
        "ring": ring,
    }
    for t in ("captured_ms", "received_ms", "confirmed_ms"):
        v = _num(f.get(t))
        if v:
            rec[t] = int(v)
    return rec


class Fuser:
    """Sliding-window fusion over live detections, grouped per site."""

    def __init__(self, cfg: TrackerConfig) -> None:
        self.cfg = cfg
        self.window: deque[tuple[float, dict]] = deque()  # (arrival wall-clock s, record)

    def add(self, rec: dict) -> None:
        self.window.append((time.time(), rec))

    def _evict(self) -> None:
        cut = time.time() - WINDOW_S
        while self.window and self.window[0][0] < cut:
            self.window.popleft()

    def run(self, field_by_site: dict[str, list[dict]] | None = None) -> dict:
        """Fuse the current window -> GeoJSON FeatureCollection dict."""
        self._evict()
        by_site: dict[str, list[dict]] = {}
        for _, rec in self.window:
            by_site.setdefault(rec.get("site") or "", []).append(rec)
        feats = []
        for site, dets in by_site.items():
            try:
                fld = (field_by_site or {}).get(site) or []
                for t in fuse(dets, cfg=self.cfg, site=site, field=fld):
                    feats.append(t.to_geojson())
            except Exception:  # a bad batch must not kill the loop
                log.exception("fusion failed for site %r (%d dets)", site, len(dets))
        return {"type": "FeatureCollection", "features": feats,
                "generated_ms": int(time.time() * 1000),
                "window_detections": len(self.window)}


async def run() -> None:
    import redis.asyncio as aioredis

    if not REDIS_URL:
        raise SystemExit("REDIS_URL is required")
    # socket_timeout must exceed the XREADGROUP block interval: newer redis-py
    # applies it to blocking reads, and the default tripped mid-block (observed
    # with redis 8.x against Azure gov Redis).
    r = aioredis.from_url(REDIS_URL, decode_responses=False,
                          socket_timeout=REFUSE_INTERVAL_S + 15,
                          socket_connect_timeout=10, health_check_interval=30)
    await r.ping()
    try:
        await r.xgroup_create(STREAM, GROUP, id="$", mkstream=True)
        log.info("created consumer group %s on %s", GROUP, STREAM)
    except Exception:
        pass  # group exists

    cfg = TrackerConfig()
    fuser = Fuser(cfg)
    log.info("tracker live: stream=%s group=%s window=%ss clock=%s -> %s",
             STREAM, GROUP, WINDOW_S, cfg.clock_field, TRACKS_KEY)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async def load_field() -> dict[str, list[dict]]:
        """sensors:audio -> {site: [{device_id, lat, lon, ring}]} for sensors
        heard from within field_stale_s (silence from a dead sensor proves
        nothing). Best-effort: an empty field just disables negative evidence."""
        out: dict[str, list[dict]] = {}
        try:
            raw = await r.hgetall(SENSORS_HASH)
            now_ms = time.time() * 1000
            for dev, blob in raw.items():
                try:
                    m = json.loads(_dec(blob))
                    seen = float(m.get("recv_ms") or m.get("last_ms") or 0)
                    if now_ms - seen > cfg.field_stale_s * 1000:
                        continue
                    lat, lon = float(m["lat"]), float(m["lon"])
                except (TypeError, ValueError, KeyError):
                    continue
                if not (lat or lon):
                    continue   # no GPS fix — can't place its silence
                out.setdefault(m.get("site") or "", []).append({
                    "device_id": _dec(dev), "lat": lat, "lon": lon,
                    "ring": m.get("ring") or "quad",
                })
        except Exception:
            log.exception("sensor field load failed; negative evidence disabled")
        return out

    last_fuse = 0.0
    dirty = False
    last_reset = int(time.time() * 1000)   # ignore reset signals from before boot
    field_by_site = await load_field()
    last_field = time.time()
    while not stop.is_set():
        try:
            if time.time() - last_field >= FIELD_REFRESH_S:
                field_by_site = await load_field()
                last_field = time.time()
            rst = await r.get(RESET_KEY)
            if rst and int(rst) > last_reset:
                n = len(fuser.window)
                fuser.window.clear()
                last_reset = int(rst)
                dirty = True   # republish (now empty) tracks:live promptly
                log.info("tracks reset requested — dropped %d windowed detections", n)
            resp = await r.xreadgroup(GROUP, CONSUMER, {STREAM: ">"},
                                      count=200, block=int(REFUSE_INTERVAL_S * 1000))
            if resp:
                ids = []
                for _stream, entries in resp:
                    for eid, fields in entries:
                        ids.append(eid)
                        rec = to_record(fields)
                        if rec is not None:
                            fuser.add(rec)
                            dirty = True
                if ids:
                    await r.xack(STREAM, GROUP, *ids)
            # re-fuse when new data arrived, or periodically so eviction shows
            now = time.time()
            if (dirty or now - last_fuse >= max(REFUSE_INTERVAL_S * 4, 20)) \
                    and now - last_fuse >= REFUSE_INTERVAL_S:
                fc = fuser.run(field_by_site)
                await r.set(TRACKS_KEY, json.dumps(fc), ex=TRACK_TTL_S)
                if fc["features"]:
                    log.info("published %d track(s) (%d dets in window)",
                             len(fc["features"]), fc["window_detections"])
                    # Mirror to history so ended runs stay reviewable.
                    now_ms = int(now * 1000)
                    pipe = r.pipeline()
                    for feat in fc["features"]:
                        tid = (feat.get("properties") or {}).get("track_id")
                        if not tid:
                            continue
                        feat["properties"]["last_seen_ms"] = now_ms
                        pipe.hset(HISTORY_KEY, tid, json.dumps(feat))
                        pipe.zadd(HISTORY_INDEX_KEY, {tid: now_ms})
                    cutoff = now_ms - HISTORY_TTL_S * 1000
                    stale = await r.zrangebyscore(HISTORY_INDEX_KEY, 0, cutoff)
                    if stale:
                        pipe.hdel(HISTORY_KEY, *stale)
                        pipe.zremrangebyscore(HISTORY_INDEX_KEY, 0, cutoff)
                    await pipe.execute()
                last_fuse, dirty = now, False
        except asyncio.CancelledError:
            break
        except aioredis.TimeoutError:
            continue  # blocked read with no traffic — an idle tick, not an error
        except Exception:
            log.exception("tracker loop error; retrying in 5s")
            await asyncio.sleep(5)
    await r.aclose()
    log.info("tracker stopped")


if __name__ == "__main__":
    asyncio.run(run())
