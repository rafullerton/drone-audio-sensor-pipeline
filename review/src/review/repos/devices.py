"""Device repositories for the Multi-view picker.

Liveness here must reflect **audio delivery** — "can I build a live spectrogram
for this device right now?" — NOT the IoT Hub management connection. Bridge-fed
Shaw sensors deliver audio but hold no direct IoT Hub link, so a twin
``connection_state`` check wrongly calls them offline. So the device list +
liveness come from the same audio-delivery heartbeat the admin Sensors page
uses, and the two pages agree.

  * HeartbeatDeviceRepo — reads ``sensors:audio`` (device_id -> {last_ms, site,
    origin, sample_rate}) + ``sensors:audio_count``, both stamped by the AST gate
    on every burst it sees (clean OR voice-wiped). Pure Redis — no IoT Hub.
  * LiveStreamDeviceRepo — distinct devices currently on the live audio stream
    (fallback / alternative).
"""

from __future__ import annotations

import json
import logging
import time

import redis.asyncio as aioredis

from ..live import recent_devices

log = logging.getLogger("review.devices")


def _online(last_ms: int, warn_s: int, off_s: int) -> str:
    if not last_ms:
        return "offline"
    age = (time.time() * 1000 - last_ms) / 1000
    if age <= warn_s:
        return "online"
    if age <= off_s:
        return "stale"
    return "offline"


class HeartbeatDeviceRepo:
    """Audio-delivery liveness from the AST gate's Redis heartbeats (mirrors
    admin/repos/sensors.py so the picker agrees with the admin Sensors page)."""

    source = "heartbeat"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._r = None

    async def connect(self) -> None:
        self._r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._r.ping()
        log.info("device picker: audio-delivery heartbeats (%s)", self._cfg.heartbeat_hash)

    async def list_devices(self) -> list[dict]:
        if self._r is None:
            return []
        meta = await self._r.hgetall(self._cfg.heartbeat_hash)
        counts = await self._r.hgetall(self._cfg.heartbeat_count_hash)
        out: list[dict] = []
        for dev, blob in meta.items():
            try:
                m = json.loads(blob)
            except (TypeError, ValueError):
                m = {}
            last_ms = int(m.get("last_ms") or 0)
            out.append({
                "device_id": dev,
                "site": m.get("site", ""),
                "origin": m.get("origin", ""),
                "sample_rate": m.get("sample_rate", ""),
                "bursts": int(counts.get(dev, 0) or 0),
                "last_ms": last_ms,
                "online": _online(last_ms, self._cfg.stale_warning_seconds, self._cfg.stale_offline_seconds),
            })
        return sorted(out, key=lambda d: d["device_id"])

    async def close(self) -> None:
        if self._r is not None:
            await self._r.aclose()
            self._r = None


class LiveStreamDeviceRepo:
    source = "live"

    def __init__(self, cfg) -> None:
        self._cfg = cfg

    async def connect(self) -> None:
        log.info("device picker: live stream (%s)", self._cfg.live_stream)

    async def list_devices(self) -> list[dict]:
        devs = await recent_devices(self._cfg)
        for d in devs:
            d["online"] = "online"  # by definition — producing right now
        return devs

    async def close(self) -> None:
        pass


def build_device_repo(cfg):
    if cfg.devices_source == "live":
        return LiveStreamDeviceRepo(cfg)
    return HeartbeatDeviceRepo(cfg)
