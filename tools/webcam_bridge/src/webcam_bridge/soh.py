"""State-of-health synthesis.

Public webcams don't report battery/temp/RSSI, so the bridge renders plausible,
slowly-drifting values per feed for the admin dashboard (ported from the Shaw
bridge). Produces a SoH dict matching the simulator/phone schema; ``origin`` is
stamped from config (``webcam``).
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass


@dataclass
class FeedSohState:
    battery_percent: float
    battery_temp_deci_c: int
    battery_voltage_mv: int
    cellular_rssi_dbm: int
    last_update: float


class SohSynth:
    def __init__(self, origin: str = "webcam", seed: int = 0xB17CA3) -> None:
        self._origin = origin
        self._state: dict[str, FeedSohState] = {}
        self._rng = random.Random(seed)

    def _init(self) -> FeedSohState:
        return FeedSohState(
            battery_percent=self._rng.randint(70, 95),
            battery_temp_deci_c=self._rng.randint(220, 380),
            battery_voltage_mv=self._rng.randint(3700, 4150),
            cellular_rssi_dbm=self._rng.randint(-105, -70),
            last_update=time.monotonic(),
        )

    def telemetry(self, device_id: str, *, frames_sent: int, last_seq: int, lat: float, lon: float) -> dict:
        st = self._state.get(device_id) or self._init()
        now = time.monotonic()
        dt = now - st.last_update
        st.battery_percent = max(10.0, min(100.0, st.battery_percent + (self._rng.random() - 0.5) * (dt / 300)))
        st.battery_temp_deci_c = max(150, min(500, st.battery_temp_deci_c + int((self._rng.random() - 0.5) * (dt / 30))))
        st.battery_voltage_mv = max(3300, min(4250, st.battery_voltage_mv + int((self._rng.random() - 0.5) * 5)))
        st.cellular_rssi_dbm = max(-120, min(-50, st.cellular_rssi_dbm + int((self._rng.random() - 0.5) * (dt / 30))))
        st.last_update = now
        self._state[device_id] = st
        return {
            "deviceId": device_id,
            "ts": int(time.time() * 1000),
            "framesSent": frames_sent,
            "lastSeq": last_seq,
            "batteryPercent": int(st.battery_percent),
            "charging": True,
            "batteryTemperatureDeciC": st.battery_temp_deci_c,
            "batteryVoltageMv": st.battery_voltage_mv,
            "thermalState": "nominal",
            "networkType": "wifi",
            "cellularRssiDbm": st.cellular_rssi_dbm,
            "lat": lat,
            "lon": lon,
            "locationStatus": "fix",
            "origin": self._origin,
        }
