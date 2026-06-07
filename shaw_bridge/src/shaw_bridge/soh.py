"""State-of-health for Shaw/Argos sensors.

Argos sensors do **not** report battery/temp/voltage/RSSI, so the bridge does
NOT fabricate them — synthesizing plausible values was misleading on the
dashboard. The hardware SoH fields are reported as ``null`` with
``sohAvailable: false``; only the fields the bridge genuinely knows (frames,
sequence, location) are real. The schema still matches the phone/sim SoH so the
admin sees one shape across device types.
"""

from __future__ import annotations

import time


class SohSynth:
    """Name kept for the bridge import; no longer synthesizes hardware SoH."""

    def telemetry(
        self, device_id: str, *, frames_sent: int, last_seq: int, lat: float, lon: float
    ) -> dict:
        return {
            "deviceId": device_id,
            "ts": int(time.time() * 1000),
            "framesSent": frames_sent,
            "lastSeq": last_seq,
            # Argos sensors report no hardware SoH — surface it as unavailable
            # rather than inventing values.
            "sohAvailable": False,
            "batteryPercent": None,
            "charging": None,
            "batteryTemperatureDeciC": None,
            "batteryVoltageMv": None,
            "thermalState": None,
            "networkType": None,
            "cellularRssiDbm": None,
            "lat": lat,
            "lon": lon,
            "locationStatus": "fix",
            "origin": "argos",
        }
