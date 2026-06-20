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


class DeviceHealth:
    """Stateful, plausible battery/thermal model for one simulated phone.

    Evolves once per heartbeat (``tick``):

      * **Battery** slowly *discharges* while unplugged; when it gets low the
        phone goes on the charger and *recharges* (faster than it drained, like
        a real phone), then unplugs near full and the cycle repeats.
      * **Charging** is the boolean that drives the cycle above.
      * **Temperature** drifts toward an ambient setpoint that is markedly
        higher while charging (a phone warms up on the charger) and near ambient
        while idle, smoothed so it ramps rather than jumps.

    Each device is seeded differently so the fleet is out of phase (some
    charging, some draining, at different levels) instead of in lockstep.
    """

    AMBIENT_C = 24.0
    LOW_PCT = 18.0   # plug in at/below this
    FULL_PCT = 100.0  # unplug at/above this

    def __init__(self, rng: random.Random) -> None:
        self._rng = rng
        # Start scattered across the cycle: random level, charging iff low.
        self.battery = rng.uniform(35.0, 100.0)
        self.charging = self.battery <= 30.0
        self.temp_c = rng.uniform(self.AMBIENT_C + 1.0, self.AMBIENT_C + 4.0)
        # Radio signal: a stable per-device base for each, with light per-tick
        # jitter. The real fleet is WiFi-served (networkType=wifi), but we also
        # simulate a plausible cellular RSSI so both are visible in the admin.
        self._wifi_rssi_base = rng.randint(-72, -35)
        self._cell_rssi_base = rng.randint(-105, -75)
        # Operator override: None = autonomous cycle; True/False = pin the
        # charging state (set via the ``set_charging`` C2D command).
        self._force_charging: bool | None = None

    def set_charging(self, value: bool | None) -> None:
        """Pin charging on (True) / off (False), or release to auto (None)."""
        self._force_charging = value
        if value is not None:
            self.charging = value

    def tick(self) -> None:
        if self._force_charging is not None:
            # Pinned: hold the commanded state, still move the battery toward
            # its rail (don't auto-unplug at full / auto-plug at low).
            self.charging = self._force_charging
            if self.charging:
                self.battery += self._rng.uniform(3.0, 6.0)
            else:
                self.battery -= self._rng.uniform(1.0, 3.0)
        elif self.charging:
            self.battery += self._rng.uniform(3.0, 6.0)   # charges faster
            if self.battery >= self.FULL_PCT:
                self.battery = self.FULL_PCT
                self.charging = False                      # unplug near full
        else:
            self.battery -= self._rng.uniform(1.0, 3.0)    # slow drain
            if self.battery <= self.LOW_PCT:
                self.battery = max(self.battery, 5.0)
                self.charging = True                       # plug in when low
        self.battery = max(0.0, min(100.0, self.battery))
        # Thermal: warmer setpoint on the charger; ease toward it (not a jump).
        if self.charging:
            setpoint = self.AMBIENT_C + self._rng.uniform(9.0, 13.0)
        else:
            setpoint = self.AMBIENT_C + self._rng.uniform(1.0, 4.0)
        self.temp_c += (setpoint - self.temp_c) * 0.35

    @property
    def battery_percent(self) -> int:
        return int(round(self.battery))

    @property
    def battery_temp_deci_c(self) -> int:
        return int(round(self.temp_c * 10.0))

    @property
    def network_type(self) -> str:
        return "wifi"

    @property
    def cellular_rssi_dbm(self) -> int:
        return self._cell_rssi_base + self._rng.randint(-2, 2)

    @property
    def wifi_rssi_dbm(self) -> int:
        return self._wifi_rssi_base + self._rng.randint(-2, 2)

    @property
    def thermal_state(self) -> str:
        return "fair" if self.temp_c >= 36.0 else "nominal"


class SimulatedDevice:
    def __init__(self, cfg, station: Station, index: int, data: RedisDataPlane) -> None:
        self._cfg = cfg
        self._station = station
        self._data = data
        self._synth = BurstSynth(cfg, index,
                                 sample_clip_dir=cfg.audio.clip_dir_for(station.device_id))
        self._mgmt = build_management(cfg, station.device_id, self._on_command)
        self._rng = random.Random(cfg.fleet.seed + 1000 + index)
        self._health = DeviceHealth(random.Random(cfg.fleet.seed + 5000 + index))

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
                # Report SoH immediately so the registry shows battery/temp/
                # charging on the first read, before the first heartbeat tick.
                **self._soh_twin(),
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
            altitude=self._station.altitude,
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
        # Advance the battery/thermal model one step, then publish it both ways:
        # a D2C SoH telemetry message AND a twin reported-property patch (the
        # admin Registered tab reads SoH from the twin, not from telemetry).
        self._health.tick()
        # Signed SoH over the data plane (the IoT-twin replacement; admin reads
        # sensors:soh first). IoT telemetry/twin kept during the cutover transition.
        await self._data.send_soh(self._station.device_id, self._soh_twin())
        await self._mgmt.send_telemetry(self._soh())
        await self._mgmt.report_twin(self._soh_twin())

    def _soh_twin(self) -> dict:
        """SoH as IoT Hub twin reported properties, matching the field names the
        admin device repo reads (batteryPercent / batteryTemperatureDeciC /
        charging / cellularRssiDbm / sohReportedAtMs)."""
        h = self._health
        return {
            "batteryPercent": h.battery_percent,
            "batteryTemperatureDeciC": h.battery_temp_deci_c,
            "charging": h.charging,
            "networkType": h.network_type,
            "cellularRssiDbm": h.cellular_rssi_dbm,  # 0 on WiFi (real phones do this)
            "wifiRssiDbm": h.wifi_rssi_dbm,
            "appVersion": "sim-0.1.0",
            "state": "active" if self._active else "wiped",
            "sohReportedAtMs": _now_ms(),
        }

    def _soh(self) -> dict:
        # Plausible, evolving state of health (see DeviceHealth).
        h = self._health
        return {
            "deviceId": self._station.device_id,
            "sessionId": self._session_id,
            "ts": _now_ms(),
            "framesSent": self._frames_sent,
            "lastSeq": self._seq,
            "batteryPercent": h.battery_percent,
            "charging": h.charging,
            "batteryTemperatureDeciC": h.battery_temp_deci_c,
            "thermalState": h.thermal_state,
            "networkType": h.network_type,
            "cellularRssiDbm": h.cellular_rssi_dbm,
            "wifiRssiDbm": h.wifi_rssi_dbm,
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
        elif cmd in {"set_charging", "charge", "charging"}:
            # Pin the charging state. payload {"charging": true|false} pins it;
            # {"charging": null} (or "auto") releases back to the auto cycle.
            val = payload.get("charging", True)
            self._health.set_charging(None if val is None else bool(val))
            log.info("[%s] charging override -> %s", self.device_id, val)
            await self._mgmt.report_twin(self._soh_twin())  # reflect immediately
        elif cmd in {"auto_charging", "charge_auto"}:
            self._health.set_charging(None)
            await self._mgmt.report_twin(self._soh_twin())

    async def close(self) -> None:
        await self._mgmt.close()
