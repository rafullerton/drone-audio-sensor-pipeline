"""Raspberry Pi State-of-Health collector.

Produces the SoH dict handed to `SensorClient.send_soh()`. Field names reuse the
phone's `DeviceHealthSnapshot` vocabulary wherever a Pi has the same concept
(cpuTempC, ramAvailBytes, networkType, wifiRssiDbm, lat/lon, ...) so the admin
renders a Pi next to a phone without special-casing. Pi-native fields are added
alongside — the ingest stores SoH verbatim (`ingest/src/ingest/app.py` drops only
the envelope keys), so unknown fields survive to Redis `sensors:soh` and the
Cosmos `soh_history` time series even before any UI understands them.

THE FIELD THAT MATTERS MOST on a Pi is `throttledFlags`. Under-voltage is the
number-one cause of a Pi sensor silently degrading: the SoC drops clock, the USB
bus browns out, and the microphone starts dropping frames — with nothing in the
application logs. `vcgencmd get_throttled` is the only reliable signal, and the
"Ever" bits are sticky since boot, so a brownout at 03:00 is still visible at
noon. Treat any under-voltage as a hardware fault (bad PSU or cable), not a
software bug.

Everything here is best-effort: a missing file or absent tool yields a null
field rather than an exception. A sensor must never stop reporting health
because one probe failed.
"""

from __future__ import annotations

import glob
import json
import math
import os
import re
import shutil
import socket
import subprocess
import time

_BOOT = time.time()


def _read(path: str, default: str = "") -> str:
    try:
        with open(path, "r", errors="replace") as fh:
            return fh.read().strip("\x00\n ")
    except Exception:
        return default


def _int(path: str) -> int | None:
    raw = _read(path)
    try:
        return int(raw)
    except Exception:
        return None


def _run(cmd: list[str], timeout: float = 3.0) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout).stdout.strip()
    except Exception:
        return ""


# --- Pi hardware identity ----------------------------------------------------

def pi_identity() -> dict:
    """Board model/revision/serial from the device tree. Stable across reboots;
    useful for tying a device_id to a physical board in the field."""
    model = _read("/proc/device-tree/model") or "unknown"
    serial = ""
    revision = ""
    for line in _read("/proc/cpuinfo").splitlines():
        if line.startswith("Serial"):
            serial = line.split(":", 1)[1].strip()
        elif line.startswith("Revision"):
            revision = line.split(":", 1)[1].strip()
    return {
        "deviceType": model,               # phone-schema name; admin renders this
        "piModel": model,
        "piRevision": revision,
        "piSerial": serial,
        "hostname": socket.gethostname(),
    }


# --- throttling / power ------------------------------------------------------

# Bit layout of `vcgencmd get_throttled`. Low bits are "right now", bits 16+ are
# sticky "has happened since boot" — the sticky ones are what catch an overnight
# brownout that has already recovered by the time anyone looks.
_THROTTLE_BITS = {
    0: "underVoltageNow",
    1: "freqCappedNow",
    2: "throttledNow",
    3: "softTempLimitNow",
    16: "underVoltageEver",
    17: "freqCappedEver",
    18: "throttledEver",
    19: "softTempLimitEver",
}


def power_health() -> dict:
    """Under-voltage and thermal throttling. See the module docstring — this is
    the highest-value block on a Pi."""
    out: dict = {}
    raw = _run(["vcgencmd", "get_throttled"])          # "throttled=0x50005"
    m = re.search(r"0x([0-9a-fA-F]+)", raw)
    if m:
        bits = int(m.group(1), 16)
        out["throttledFlags"] = f"0x{bits:X}"
        for bit, name in _THROTTLE_BITS.items():
            out[name] = bool(bits & (1 << bit))
        # One rolled-up boolean so an alert rule doesn't need the bit map.
        out["powerHealthy"] = not (bits & 0xF)
    volt = _run(["vcgencmd", "measure_volts", "core"])  # "volt=1.2000V"
    m = re.search(r"([0-9.]+)V", volt)
    if m:
        out["coreVoltageV"] = float(m.group(1))
    return out


# --- CPU / memory / disk -----------------------------------------------------

def cpu_health() -> dict:
    out: dict = {}
    milli = _int("/sys/class/thermal/thermal_zone0/temp")
    if milli is not None:
        out["cpuTempC"] = round(milli / 1000.0, 1)
    khz = _int("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    if khz:
        out["cpuFreqMhz"] = khz // 1000
    kmax = _int("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq")
    if kmax:
        out["cpuFreqMaxMhz"] = kmax // 1000
    try:
        one, five, fifteen = os.getloadavg()
        ncpu = os.cpu_count() or 4
        out["loadAvg1"] = round(one, 2)
        out["loadAvg5"] = round(five, 2)
        out["loadAvg15"] = round(fifteen, 2)
        # Normalised to a percentage so it reads like the phone's cpuUsagePercent.
        out["cpuUsagePercent"] = min(100, round(100.0 * one / ncpu))
    except Exception:
        pass
    # Thermal state bucketed to the phone's vocabulary so shared UI works.
    t = out.get("cpuTempC")
    if t is not None:
        out["thermalState"] = ("critical" if t >= 80 else "severe" if t >= 75
                               else "moderate" if t >= 70 else "nominal")
    return out


def memory_health() -> dict:
    out: dict = {}
    info = {}
    for line in _read("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                info[parts[0].rstrip(":")] = int(parts[1]) * 1024
            except ValueError:
                pass
    if "MemTotal" in info:
        out["ramTotalBytes"] = info["MemTotal"]
    if "MemAvailable" in info:
        out["ramAvailBytes"] = info["MemAvailable"]
        # A 1 GB Pi 3B under a capture + FLAC workload runs close to the edge.
        out["ramLowMemory"] = info["MemAvailable"] < 96 * 1024 * 1024
    return out


def disk_health(spool_dir: str = "/var/lib/drone-sensor") -> dict:
    out: dict = {}
    try:
        usage = shutil.disk_usage("/")
        out["freeDiskBytes"] = usage.free
        out["diskTotalBytes"] = usage.total
    except Exception:
        pass
    # A read-only rootfs means the SD card has failed into protection mode — the
    # sensor keeps "running" but nothing persists. Cheap to detect, easy to miss.
    #
    # Parse per line and match the mount point EXACTLY. A substring search across
    # the whole file reports a false positive off an unrelated read-only mount —
    # /boot/firmware is mounted `ro` on a normal Ubuntu-on-Pi install, which made
    # every healthy board claim its rootfs had failed.
    out["rootfsReadOnly"] = False
    for line in _read("/proc/mounts").splitlines():
        cols = line.split()
        if len(cols) >= 4 and cols[1] == "/":
            out["rootfsReadOnly"] = "ro" in cols[3].split(",")
            break
    try:
        out["spoolBacklogFiles"] = len(glob.glob(os.path.join(spool_dir, "spool", "*.burst")))
    except Exception:
        pass
    return out


def uptime_health() -> dict:
    out: dict = {}
    up = _read("/proc/uptime").split()
    if up:
        try:
            out["bootUptimeMs"] = int(float(up[0]) * 1000)
        except ValueError:
            pass
    out["processUptimeMs"] = int((time.time() - _BOOT) * 1000)
    out["osRelease"] = _read("/etc/os-release").split("PRETTY_NAME=", 1)[-1].split("\n")[0].strip('"')
    out["kernel"] = _run(["uname", "-r"])
    return out


# --- network -----------------------------------------------------------------

def network_health() -> dict:
    """Which interface carries the data plane, and how good is it. `networkType`
    reuses the phone's vocabulary (wifi | ethernet | cellular | none) because the
    admin lowercases and buckets on exactly those strings."""
    out: dict = {"networkType": "none"}
    # Default route wins — that is the interface the bursts actually leave by.
    route = _read("/proc/net/route")
    iface = ""
    for line in route.splitlines()[1:]:
        cols = line.split()
        if len(cols) > 2 and cols[1] == "00000000":
            iface = cols[0]
            break
    if iface:
        out["networkInterface"] = iface
        # Match the systemd predictable-naming FAMILIES, not a hand-listed set.
        # A USB Wi-Fi adapter gets a MAC-derived name like `wlx00c0cab8af18`,
        # which an explicit wlan/wlp list misses — a working uplink then reports
        # networkType "none" while happily carrying the heartbeat that says so.
        if iface.startswith("wl"):                    # wlan0 wlp2s0 wlx<mac>
            out["networkType"] = "wifi"
        elif iface.startswith(("en", "eth")):         # eth0 enp0s3 enx<mac>
            out["networkType"] = "ethernet"
        elif iface.startswith(("ppp", "wwan", "usb")):
            out["networkType"] = "cellular"
        speed = _int(f"/sys/class/net/{iface}/speed")
        if speed and speed > 0:
            out["linkSpeedMbps"] = speed
    # Wi-Fi signal: /proc/net/wireless is present on every Raspbian with a wlan.
    for line in _read("/proc/net/wireless").splitlines()[2:]:
        cols = line.split()
        if len(cols) >= 4:
            try:
                # Column 3 is the signal level in dBm (may carry a trailing '.').
                out["wifiRssiDbm"] = int(float(cols[3].rstrip(".")))
            except ValueError:
                pass
            break
    ssid = _run(["iwgetid", "-r"])
    if ssid:
        out["wifiSsid"] = ssid
    return out


# --- clock trust -------------------------------------------------------------

def clock_health() -> dict:
    """A Pi 3B has NO battery-backed RTC. On a cold boot without network it comes
    up in 1970 (or at the last-shutdown time faked by fake-hwclock), and every
    `captured_ms` it stamps is wrong — which silently poisons archive windowing
    downstream. So the daemon refuses to stream until this reports synchronised,
    and reports the state on every heartbeat so an operator can see why a sensor
    is quiet."""
    out: dict = {}
    status = _run(["timedatectl", "show", "--property=NTPSynchronized",
                   "--property=TimeUSec", "--value"])
    lines = status.splitlines()
    synced = bool(lines) and lines[0].strip().lower() in ("yes", "true", "1")
    out["ntpSynchronized"] = synced
    out["clockYear"] = time.gmtime().tm_year
    # A plausible year is the backstop when timedatectl is unavailable.
    out["clockPlausible"] = time.gmtime().tm_year >= 2024
    out["clockSource"] = "gps" if os.path.exists("/dev/pps0") else ("ntp" if synced else "none")
    return out


# --- capture / radio counters (supplied by the daemon) -----------------------

# ---------------------------------------------------------------- IMU ----
# Field names, thresholds and the orientation deadband mirror the Android probe
# (phone/.../health/ImuProbe.kt) EXACTLY, so one admin view can read a Bonded
# phone, a Gauger monitor and a Pi kit without special-casing any of them.
#
# Read through the kernel's IIO sysfs interface (/sys/bus/iio/devices/iio:deviceN),
# which is how an I2C IMU shows up once its driver is loaded — MPU-6050
# (inv_mpu6050), ICM-20948, LSM9DS1, BNO055 and friends all land there. No
# third-party library and no new dependency: a kit with no IMU simply reports
# imuStatus="no-accel", which is the honest answer rather than a missing block.
_IIO_ROOT = "/sys/bus/iio/devices"
_MOVING_WOBBLE_G = 0.08      # same as ImuProbe.MOVING_WOBBLE_G
_MOVING_GYRO_DPS = 3.0       # same as ImuProbe.MOVING_GYRO_DPS
_DOMINANT_AXIS_COS = 0.9     # cos(~26°) — same deadband as ImuProbe
_IMU_SAMPLES = 5             # same burst size as ImuProbe.SAMPLE_TARGET
_G = 9.80665


def _iio_devices() -> list[str]:
    try:
        return sorted(os.path.join(_IIO_ROOT, d) for d in os.listdir(_IIO_ROOT)
                      if d.startswith("iio:device"))
    except Exception:
        return []


def _iio_float(path: str) -> float | None:
    raw = _read(path)
    try:
        return float(raw)
    except Exception:
        return None


def _find_imu() -> tuple[str | None, str | None]:
    """Return (accel_device_path, gyro_device_path) — may be the same device."""
    accel = gyro = None
    for dev in _iio_devices():
        if accel is None and os.path.exists(os.path.join(dev, "in_accel_x_raw")):
            accel = dev
        if gyro is None and os.path.exists(os.path.join(dev, "in_anglvel_x_raw")):
            gyro = dev
    return accel, gyro


def _iio_vector(dev: str, prefix: str) -> tuple[float, float, float] | None:
    """One (x,y,z) reading in SI units: raw * scale (+ offset when exposed)."""
    scale = _iio_float(os.path.join(dev, f"{prefix}_scale"))
    if scale is None:
        scale = 1.0
    offset = _iio_float(os.path.join(dev, f"{prefix}_offset")) or 0.0
    out = []
    for axis in ("x", "y", "z"):
        raw = _iio_float(os.path.join(dev, f"{prefix}_{axis}_raw"))
        if raw is None:
            return None
        out.append((raw + offset) * scale)
    return out[0], out[1], out[2]


def imu_health() -> dict:
    """IMU status: resting attitude + whether the kit is being handled.

    NOTE vs the Android probe: there is no significant-motion trigger sensor on a
    Pi, so there is NO between-heartbeat latch — `imuMotionWatch="unsupported"`
    says so explicitly, and `imuMotionEvents` is deliberately OMITTED rather than
    reported as 0 (which would read as "watched, nothing happened"). A Pi kit
    therefore only knows it is being moved if a heartbeat lands mid-disturbance.

    Axes are BOARD-relative (the IMU's own frame, however it is mounted), so
    `imuTiltDeg` is only meaningful as a delta from that kit's own baseline —
    exactly as on the phones, where per-unit resting tilt also varies.
    """
    out: dict = {}
    accel_dev, gyro_dev = _find_imu()
    sensors = [n for n, d in (("accel", accel_dev), ("gyro", gyro_dev)) if d]
    out["imuSensors"] = ",".join(sensors) if sensors else "none"
    out["imuMotionWatch"] = "unsupported"   # no significant-motion hardware on a Pi
    if accel_dev is None:
        out["imuStatus"] = "no-accel"
        return out

    samples: list[tuple[float, float, float]] = []
    gyro_max_dps = -1.0
    try:
        for _ in range(_IMU_SAMPLES):
            v = _iio_vector(accel_dev, "in_accel")
            if v is not None:
                samples.append(v)
            if gyro_dev is not None:
                g = _iio_vector(gyro_dev, "in_anglvel")
                if g is not None:
                    # IIO angular velocity is rad/s; report deg/s like the phones.
                    dps = math.degrees(math.sqrt(g[0] ** 2 + g[1] ** 2 + g[2] ** 2))
                    gyro_max_dps = max(gyro_max_dps, dps)
            time.sleep(0.06)     # ~SENSOR_DELAY_UI, so the burst spans ~0.3 s
    except Exception as exc:  # noqa: BLE001 — a flaky IMU must never sink the SoH
        out["imuStatus"] = "err-sample"
        out["imuError"] = str(exc)[:200]
        return out

    if not samples:
        out["imuStatus"] = "err-empty"
        return out

    n = len(samples)
    mx = sum(s[0] for s in samples) / n
    my = sum(s[1] for s in samples) / n
    mz = sum(s[2] for s in samples) / n
    mean = math.sqrt(mx * mx + my * my + mz * mz)
    mags = [math.sqrt(x * x + y * y + z * z) for x, y, z in samples]

    out["imuStatus"] = "ok"
    out["imuSamples"] = n
    out["imuAccelMagG"] = round(mean / _G, 2)
    if mean > 0.5:
        out["imuTiltDeg"] = round(math.degrees(math.acos(max(-1.0, min(1.0, mz / mean)))), 1)
        nx, ny, nz = mx / mean, my / mean, mz / mean
        d = _DOMINANT_AXIS_COS
        out["imuOrientation"] = (
            "face-up" if nz >= d else "face-down" if nz <= -d else
            "upright" if ny >= d else "inverted" if ny <= -d else
            "landscape-left" if nx >= d else "landscape-right" if nx <= -d else "tilted"
        )
    else:
        out["imuOrientation"] = "freefall?"
    if gyro_max_dps >= 0:
        out["imuGyroMagDps"] = round(gyro_max_dps, 1)
    wobble = (max(mags) - min(mags)) / _G if mags else 0.0
    out["imuAccelWobbleG"] = round(wobble, 2)
    out["imuMoving"] = bool(
        wobble > _MOVING_WOBBLE_G
        or abs(mean / _G - 1.0) > _MOVING_WOBBLE_G
        or (gyro_max_dps >= 0 and gyro_max_dps > _MOVING_GYRO_DPS)
    )
    return out


def collect(
    *,
    app_version: str,
    capture: dict | None = None,
    gps: dict | None = None,
    lora: dict | None = None,
    extra: dict | None = None,
    spool_dir: str = "/var/lib/drone-sensor",
) -> dict:
    """Assemble the full SoH payload.

    `capture`, `gps`, `lora` and `extra` are merged verbatim — the ingest stores
    whatever it is handed, so a new probe can be added here and will land in
    Redis and `soh_history` with no server change.
    """
    soh: dict = {
        "appVersion": app_version,
        "sohReportedAtMs": int(time.time() * 1000),
    }
    for block in (pi_identity(), power_health(), cpu_health(), memory_health(),
                  disk_health(spool_dir), uptime_health(), network_health(),
                  clock_health(), imu_health()):
        soh.update(block)
    for block in (capture, gps, lora, extra):
        if block:
            soh.update(block)
    return soh


if __name__ == "__main__":  # quick probe: python3 pi_soh.py
    print(json.dumps(collect(app_version="pi-kit-dev"), indent=2, sort_keys=True))
