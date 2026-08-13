"""NMEA GPS reader for LoRa/GPS HATs (Dragino LoRa/GPS HAT, Waveshare, u-blox USB).

Many Pi LoRa HATs carry a GNSS receiver on the same board, which is worth wiring
up for two independent reasons:

  1. POSITION — `latitude`/`longitude` on the SoH heartbeat and on each burst
     manifest. The ingest turns bare lat/lon into a structured `location` object
     (`redis_sink.set_soh`), so the admin's fix-time indicator works with no extra
     fields. Never send 0/0: the pipeline treats Null Island as "no fix" and a
     station there becomes archive-only with no detection.

  2. TIME — a Pi 3B has no battery-backed RTC. Without a network it boots to 1970
     and stamps every burst wrong. A GPS fix is an authoritative clock that works
     with no uplink at all, which matters for exactly the disconnected deployments
     a LoRa sideband implies.

Reads NMEA sentences off a serial device with no external dependency (pyserial is
used when present, else the device is read as a plain file — a UART on Linux
behaves well enough for line-oriented NMEA at 9600 baud).
"""

from __future__ import annotations

import threading
import time

# Dragino LoRa/GPS HAT presents the GNSS UART here once the Pi serial console is
# freed. Waveshare boards and u-blox USB dongles commonly appear as the others.
DEFAULT_PORTS = ("/dev/serial0", "/dev/ttyS0", "/dev/ttyAMA0", "/dev/ttyUSB0", "/dev/ttyACM0")


def _nmea_checksum_ok(line: str) -> bool:
    if "*" not in line or not line.startswith("$"):
        return False
    body, _, given = line[1:].partition("*")
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(given[:2], 16)
    except ValueError:
        return False


def _dm_to_deg(value: str, hemi: str) -> float | None:
    """NMEA ddmm.mmmm -> signed decimal degrees."""
    if not value or "." not in value:
        return None
    try:
        dot = value.index(".")
        deg = float(value[: dot - 2])
        minutes = float(value[dot - 2:])
    except (ValueError, IndexError):
        return None
    dec = deg + minutes / 60.0
    if hemi in ("S", "W"):
        dec = -dec
    return dec


class GpsReader:
    """Background NMEA reader. `snapshot()` is cheap and thread-safe."""

    def __init__(self, port: str | None = None, baud: int = 9600) -> None:
        self.port = port
        self.baud = baud
        self._lock = threading.Lock()
        self._fix: dict = {"gpsFixQuality": 0, "locationStatus": "absent"}
        self._last_fix_mono = 0.0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> bool:
        """Begin reading. Returns False if no GPS device could be opened, in which
        case the caller simply runs without GPS (a static sensor can be positioned
        server-side instead)."""
        port = self.port or self._autodetect()
        if not port:
            return False
        self.port = port
        self._thread = threading.Thread(target=self._loop, name="gps", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def _autodetect(self) -> str | None:
        import os
        for cand in DEFAULT_PORTS:
            if os.path.exists(cand):
                return cand
        return None

    def _open(self):
        try:
            import serial  # pyserial, if installed
            return serial.Serial(self.port, self.baud, timeout=2)
        except ImportError:
            return open(self.port, "r", errors="replace")   # plain UART read
        except Exception:
            return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            handle = self._open()
            if handle is None:
                time.sleep(5)
                continue
            try:
                while not self._stop.is_set():
                    raw = handle.readline()
                    line = raw.decode("ascii", "replace") if isinstance(raw, bytes) else raw
                    line = line.strip()
                    if line and _nmea_checksum_ok(line):
                        self._consume(line)
            except Exception:
                time.sleep(2)
            finally:
                try:
                    handle.close()
                except Exception:
                    pass

    def _consume(self, line: str) -> None:
        f = line.split(",")
        tag = f[0][-3:]
        if tag == "GGA" and len(f) >= 15:
            quality = int(f[6]) if f[6].isdigit() else 0
            lat = _dm_to_deg(f[2], f[3])
            lon = _dm_to_deg(f[4], f[5])
            if quality > 0 and lat is not None and lon is not None and not (lat == 0 and lon == 0):
                fix = {
                    "latitude": round(lat, 7),
                    "longitude": round(lon, 7),
                    "gpsFixQuality": quality,
                    "locationStatus": "ok",
                }
                try:
                    fix["gpsSatellites"] = int(f[7])
                except ValueError:
                    pass
                try:
                    # HDOP -> a rough horizontal accuracy in metres. The admin
                    # reads gpsAccuracyM when building the location object.
                    hdop = float(f[8])
                    fix["gpsHdop"] = hdop
                    fix["gpsAccuracyM"] = round(hdop * 2.5, 1)
                except ValueError:
                    pass
                try:
                    fix["altitude"] = float(f[9])
                except ValueError:
                    pass
                with self._lock:
                    self._fix.update(fix)
                    self._last_fix_mono = time.monotonic()
            else:
                with self._lock:
                    self._fix["gpsFixQuality"] = quality
                    if self._last_fix_mono == 0.0:
                        self._fix["locationStatus"] = "unavailable"

    def snapshot(self) -> dict:
        """Current fix plus its age. Stale fixes are still reported (a static
        sensor's last known position stays valid) but the age makes that visible."""
        with self._lock:
            out = dict(self._fix)
            if self._last_fix_mono:
                out["gpsFixAgeMs"] = int((time.monotonic() - self._last_fix_mono) * 1000)
        out["gpsPort"] = self.port or ""
        return out

    def has_fix(self) -> bool:
        with self._lock:
            return self._last_fix_mono > 0.0


if __name__ == "__main__":  # python3 pi_gps.py — watch the fix come up
    import json
    g = GpsReader()
    if not g.start():
        raise SystemExit("no GPS device found on " + ", ".join(DEFAULT_PORTS))
    print(f"reading {g.port} …")
    while True:
        print(json.dumps(g.snapshot(), sort_keys=True))
        time.sleep(2)
