"""Sensor liveness from AUDIO DELIVERY, not detections.

The AST voice gate stamps a per-device heartbeat in Redis on every burst it
sees (clean OR voice-wiped), so this reflects "is the sensor actually delivering
audio" independent of whether anything was detected or the audio was voice-
removed. Reads the two hashes the gate maintains:
  sensors:audio        device_id -> {"last_ms","site","origin","sample_rate"}
  sensors:audio_count  device_id -> total bursts delivered
"""

from __future__ import annotations

import json
import logging

from ..site import classify_routing, normalize_site
import time

log = logging.getLogger("admin.sensors")


def _online(last_ms: int, warn_s: int, off_s: int) -> str:
    if not last_ms:
        return "offline"
    age = (time.time() * 1000 - last_ms) / 1000
    if age <= warn_s:
        return "online"
    if age <= off_s:
        return "stale"
    return "offline"


class SensorsRepo:
    """Audio-delivery liveness, read from the AST gate's Redis heartbeats."""

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._r = None

    async def connect(self) -> None:
        import redis.asyncio as aioredis

        self._r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._r.ping()
        log.info("sensors liveness from audio heartbeats (%s)", self._cfg.heartbeat_hash)

    async def list_sensors(self) -> list[dict]:
        if self._r is None:
            return []
        meta = await self._r.hgetall(self._cfg.heartbeat_hash)
        counts = await self._r.hgetall(self._cfg.heartbeat_count_hash)
        # Per-device Barrel Proof (signature) state, stamped by ingest:
        #   verified -> green, failed -> red, unsigned/absent -> yellow.
        # Value is JSON {state, expires_at, enrolled_at, at} (legacy: a bare string).
        try:
            keystates = await self._r.hgetall("sensors:keystate")
        except Exception:
            keystates = {}
        out: list[dict] = []
        for dev, blob in meta.items():
            try:
                m = json.loads(blob)
            except (TypeError, ValueError):
                m = {}
            last_ms = int(m.get("last_ms") or 0)
            bursts = int(counts.get(dev, 0) or 0)
            online = _online(last_ms, self._cfg.stale_warning_seconds, self._cfg.stale_offline_seconds)
            # Prune stray one-off test senders: offline AND a tiny lifetime burst
            # count. Real sensors deliver thousands; a manual ingest probe (e.g.
            # WEBCAM-PROBE-0x) leaves a handful and a heartbeat that never expires.
            thr = self._cfg.stray_prune_min_bursts
            if thr > 0 and online == "offline" and bursts < thr:
                continue
            out.append({
                "device_id": dev,
                "site": normalize_site(m.get("site", ""), dev, m.get("origin", "")),
                "origin": m.get("origin", ""),
                "routing": classify_routing(m.get("origin", ""), dev),
                "sample_rate": m.get("sample_rate", ""),
                "lat": _float_or_none(m.get("lat")),
                "lon": _float_or_none(m.get("lon")),
                "bursts": bursts,
                "last_audio_ms": last_ms,
                "online": online,
                **_key_fields(keystates.get(dev, "")),
            })
        return sorted(out, key=lambda d: d["device_id"])

    async def close(self) -> None:
        if self._r is not None:
            await self._r.aclose()
            self._r = None


def _float_or_none(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _key_fields(raw: str) -> dict:
    """Parse the Barrel Proof keystate (JSON {state,expires_at,enrolled_at}; legacy
    bare string) into row fields for the Sensors stoplight + expire/last-register."""
    if not raw:
        return {"key_state": "", "key_expires_ms": None, "key_enrolled_ms": None}
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            exp = d.get("expires_at")
            enr = d.get("enrolled_at")
            return {
                "key_state": d.get("state", ""),
                "key_expires_ms": int(exp) * 1000 if exp else None,
                "key_enrolled_ms": int(enr) * 1000 if enr else None,
            }
    except (TypeError, ValueError):
        pass
    return {"key_state": raw, "key_expires_ms": None, "key_enrolled_ms": None}
