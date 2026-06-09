"""A single simulated sensor phone.

Ties the two planes together for one station:

  * **management** — periodic SoH telemetry to IoT Hub; reacts to commands.
  * **data** — emits a FLAC audio burst into the Redis stream on demand.

The device owns its session identity and SoH counters. The :mod:`fleet`
scheduler decides *when* it bursts and *whether* the burst is drone or noise;
the device owns *how*.
"""

from __future__ import annotations

import logging
import random
import time
import uuid

from .audio import BurstSynth
from .dataplane import RedisDataPlane
from .fixtures import Station
from .management import build_management

log = logging.getLogger("dronesim.device")


def _now_ms() -> int:
    return int(time.time() * 1000)


class SimulatedDevice:
    def __init__(self, cfg, station: Station, index: int, data: RedisDataPlane) -> None:
        self._cfg = cfg
        self._station = station
        self._data = data
        self._synth = BurstSynth(cfg, index)
        self._mgmt = build_management(cfg, station.device_id, self._on_command)
        self._rng = random.Random(cfg.fleet.seed + 1000 + index)

        self._session_id = uuid.uuid4().hex
        self._seq = 0
        self._frames_sent = 0
        self._active = True  # a wipe/revoke command flips this off

    @property
    def device_id(self) -> str:
        return self._station.device_id

    @property
    def active(self) -> bool:
        return self._active

    @property
    def uses_real_clips(self) -> bool:
        return self._synth.uses_real_clips

    @property
    def uses_sample_clips(self) -> bool:
        return self._synth.uses_sample_clips

    async def start(self) -> None:
        await self._mgmt.connect()
        await self._mgmt.report_twin(
            {
                "appVersion": "sim-0.1.0",
                "origin": self._cfg.origin,
                "site": self._station.site_label,
                "location": {"lat": self._station.latitude, "lon": self._station.longitude},
                "state": "active",
            }
        )

    async def emit_burst(self, *, drone: bool) -> dict | None:
        """Generate one burst and push it to the data plane. Returns a
        {device_id, label, source} record for ground-truth logging, or None if
        the device has been deactivated by a command.

        In sample-clip replay the audio is the next clip from the device's
        chosen file (drone flag ignored); ``label`` is "sample" and ``source``
        is "<file>@<offset>s" so the per-file ground_truth.json can be
        cross-referenced. Otherwise ``label`` is the scheduled "drone"/"noise"."""
        if not self._active:
            return None
        flac = self._synth.burst(drone=drone)
        self._seq += 1
        self._frames_sent += 1
        await self._data.publish_burst(
            device_id=self._station.device_id,
            session_id=self._session_id,
            seq=self._seq,
            sample_rate=self._cfg.audio.sample_rate,
            duration_ms=int(self._cfg.audio.burst_seconds * 1000),
            captured_ms=_now_ms(),
            latitude=self._station.latitude,
            longitude=self._station.longitude,
            site_label=self._station.site_label,
            flac=flac,
            origin=self._cfg.origin,
        )
        # Label/source come from the synth's actual decision: a scheduled drone
        # may be served as an injected positive even during sample-clip replay,
        # so trust last_label over uses_sample_clips here.
        return {"device_id": self._station.device_id,
                "label": self._synth.last_label,
                "source": self._synth.last_source}

    async def send_heartbeat(self) -> None:
        if not self._active:
            return
        await self._mgmt.send_telemetry(self._soh())

    def _soh(self) -> dict:
        # Plausible, lightly-jittered state of health.
        return {
            "deviceId": self._station.device_id,
            "sessionId": self._session_id,
            "ts": _now_ms(),
            "framesSent": self._frames_sent,
            "lastSeq": self._seq,
            "batteryPercent": self._rng.randint(55, 100),
            "thermalState": self._rng.choice(["nominal", "nominal", "fair"]),
            "networkType": self._rng.choice(["cellular", "wifi"]),
            "cellularRssiDbm": self._rng.randint(-105, -70),
            "lat": self._station.latitude,
            "lon": self._station.longitude,
            "locationStatus": "fix",
        }

    async def _on_command(self, command: str, payload: dict) -> None:
        cmd = (command or "").lower()
        if cmd in {"wipe", "wipe_device", "revoke"}:
            log.warning("[%s] deactivating on command: %s", self.device_id, cmd)
            self._active = False
            await self._mgmt.report_twin({"state": "wipe_sent"})
        elif cmd in {"set_state", "setstate"}:
            new_state = payload.get("state", "active")
            self._active = new_state == "active"
            await self._mgmt.report_twin({"state": new_state})
        elif cmd in {"reboot"}:
            self._session_id = uuid.uuid4().hex
            self._seq = 0
            await self._mgmt.report_twin({"state": "active", "lastReboot": _now_ms()})

    async def close(self) -> None:
        await self._mgmt.close()
